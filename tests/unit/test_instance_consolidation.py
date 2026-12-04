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
EMPTY = TargetOrg({}, frozenset(), frozenset())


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
    subjects: dict[str, set[str]] | set[str] | None = None,
    target: TargetOrg | None = None,
    targets: dict[str, TargetOrg] | None = None,
    rules: Any = None,
    signs_in: dict[str, list[str]] | None = None,
    groups: dict[str, set[str]] | None = None,
    links: dict[str, dict[str, list[str]]] | None = None,
    bundle: str = "b1",
) -> Any:
    orgs = sorted({r["org"] for r in rows})
    return plan(
        bundle=bundle,
        source=SOURCE,
        rules=parse_map(rules),
        namespace_rows=rows,
        selected={o: sorted(r["namespace"] for r in rows if r["org"] == o) for o in orgs},
        grant_subjects=subjects if isinstance(subjects, dict) else {"acme": subjects or set()},
        groups=groups or {},
        links=links or {},
        revoked=set(),
        targets=targets or {"acme": target or EMPTY},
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
    landed = TargetOrg(
        {**target.namespaces, "alice-legacy": {}, "team": {}},
        target.subjects | {"alice-legacy"},
        frozenset(),
        landed=frozenset(
            {("alice-legacy", f"{SOURCE}/acme/alice"), ("team", f"{SOURCE}/acme/team")}
        ),
    )
    again = _plan(
        rows,
        subjects={"alice"},
        target=landed,
        rules=refused.proposals,
        signs_in={"alice@x": ["acme/alice-legacy"]},
    )
    assert again.problems == [] and again.digest == ok.digest


def test_collisions_and_unknown_subjects_refuse_the_plan() -> None:
    rows = [_ns("acme", "team", "ci-bot"), _ns("acme", "u-ann-ab12cd34", "x")]
    target = TargetOrg({"team": {"kind": "memory"}}, frozenset(), frozenset({"eng"}))
    p = _plan(rows, subjects={"ci-bot", "group:eng", "group:ops", "sa:ci", "bob@x"}, target=target)
    assert p.proposals["namespaces"]["acme/team"] == {"rename": "team-legacy"}
    assert "acme/u-ann-ab12cd34" in p.proposals["namespaces"]  # the form JIT gives a person
    assert p.proposals["subjects"] == {"acme/ci-bot": "drop", "acme/group:eng": "drop"}
    decided = {s.subject: s.action for s in p.subjects}
    assert decided == {"group:ops": "keep", "sa:ci": "drop", "bob@x": "keep"}


def test_principals_of_a_shared_target_org_need_the_map() -> None:
    """`everyone`, `user:` and `agent:` also name the target org's own people once it
    serves others; in an org the import alone lands in, they stay."""
    rows = [_ns("acme", "team", "x")]
    subjects = {"x", "everyone", "user:42", "agent:helper"}
    alone = _plan(rows, subjects=subjects, rules={"subjects": {"acme/x": "drop"}})
    assert alone.problems == []
    shared = TargetOrg({"theirs": {"kind": "memory"}}, frozenset(), frozenset())
    p = _plan(rows, subjects=subjects, target=shared, rules={"subjects": {"acme/x": "drop"}})
    assert p.proposals["subjects"] == {
        "acme/everyone": "drop",
        "acme/user:42": "drop",
        "acme/agent:helper": "drop",
    }
    kept = _plan(
        rows,
        subjects=subjects,
        target=shared,
        rules={"subjects": {"acme/x": "drop", **dict.fromkeys(p.proposals["subjects"], "keep")}},
    )
    assert kept.problems == []


def test_two_end_users_never_land_as_one() -> None:
    rows = [_ns("acme", "team", "x")]
    rules = {"subjects": {"acme/x": "drop", "acme/user:a": "user:c", "acme/user:b": "user:c"}}
    target = TargetOrg({}, frozenset({"user:c"}), frozenset())
    p = _plan(rows, subjects={"x", "user:a", "user:b"}, target=target, rules=rules)
    assert any("both land as 'user:c'" in s for s in p.problems)


def test_two_source_orgs_into_one_target_org() -> None:
    """A name or group two source orgs both bring to one target org refuses the plan, and
    each org's principals are shared with the other's."""
    rows = [_ns("a", "team", "x"), _ns("b", "team", "x")]
    rules = {"orgs": {"a": "t", "b": "t"}, "subjects": {"a/x": "drop", "b/x": "drop"}}
    p = _plan(
        rows,
        subjects={"a": {"x", "everyone"}, "b": {"x"}},
        targets={"t": EMPTY},
        rules=rules,
        groups={"a": {"eng"}, "b": {"eng"}},
    )
    assert "b: team and a/team both land on namespace 'team'" in p.problems
    assert any("group 'eng' of a and of b both land in t" in s for s in p.problems)
    assert p.proposals["subjects"] == {"a/everyone": "drop"}


def test_an_email_another_account_signs_in_with_refuses_the_claim() -> None:
    rows = [_account("acme", "bob", "Bob@X")]
    p = _plan(rows, signs_in={"bob@x": ["other/bob"]})
    assert p.proposals == {"subjects": {"acme/bob": "drop"}}  # another org: never mapped
    p = _plan(rows, signs_in={"bob@x": ["acme/robert"]})
    assert p.proposals == {"subjects": {"acme/bob": "robert"}}
    # Its single sign-on links land with it under the same issuer: each email counts.
    links = {"acme": {"bob": ["bob.old@x"]}}
    p = _plan(rows, signs_in={"bob.old@x": ["other/b"]}, links=links)
    assert p.problems == []
    p = _plan(
        rows, signs_in={"bob.old@x": ["other/b"]}, links=links, rules={"sso_same_issuer": True}
    )
    assert p.proposals == {"subjects": {"acme/bob": "drop"}}


def test_a_resumed_run_plans_the_same_digest() -> None:
    rows = [_account("acme", "alice", "alice@x"), _ns("acme", "team", "alice")]
    subjects = {"alice", "group:eng", "user:7"}
    first = _plan(rows, subjects=subjects, groups={"acme": {"eng"}})
    assert first.problems == []
    landed = TargetOrg(
        {"alice": {"kind": "memory"}, "team": {"kind": "memory"}},
        frozenset({"alice"}),
        frozenset({"eng"}),
        landed=frozenset(
            {
                ("alice", f"{SOURCE}/acme/alice"),
                ("team", f"{SOURCE}/acme/team"),
                ("group:eng", f"{SOURCE}/acme/group:eng"),
            }
        ),
    )
    again = _plan(
        rows,
        subjects=subjects,
        target=landed,
        groups={"acme": {"eng"}},
        signs_in={"alice@x": ["acme/alice"]},
    )
    assert again.problems == [] and again.digest == first.digest
    other = _plan(
        rows,
        subjects=subjects,
        target=TargetOrg(landed.namespaces, landed.subjects, landed.groups),
        groups={"acme": {"eng"}},
    )
    assert other.problems  # the same names, not landed by this source
    assert _plan(rows, subjects=subjects, bundle="b2").digest != first.digest


def test_names_and_flags_the_map_refuses() -> None:
    p = _plan(
        [_ns("acme", "team", "x"), _ns("acme", "notes", "x")],
        subjects={"x"},
        rules={
            "namespaces": {"acme/team": {"merge": "t"}, "acme/notes": {"rename": "col-notes"}},
            "subjects": {"acme/x": "drop"},
        },
    )
    assert any("no memory namespace 't'" in s for s in p.problems)
    assert any("'col-notes' is a reserved name" in s for s in p.problems)
    with pytest.raises(MapError, match="namespaces.acme/team"):
        parse_map({"namespaces": {"acme/team": {"rename": "a", "merge": "b"}}})
    with pytest.raises(MapError, match="unknown map keys"):
        parse_map({"namespace": {}})
    with pytest.raises(MapError, match="sso_same_issuer: expected true or false"):
        parse_map({"sso_same_issuer": "false"})
    with pytest.raises(MapError, match="grants: expected true or false"):
        parse_map({"namespaces": {"acme/team": {"merge": "t", "grants": "no"}}})


def test_one_namespace_brings_the_accounts_and_groups_its_grants_name() -> None:
    rows = [
        _account("acme", "alice", "a@x"),
        _account("acme", "bob", "b@x"),
        _account("acme", "carol", "c@x"),
        _account("acme", "dan", "d@x"),
        _ns("acme", "team", "alice"),
        _ns("acme", "acl-mirror", "alice"),
    ]
    grants = [
        {"org": "acme", "namespace": "team", "subject": "bob"},
        {"org": "acme", "namespace": "team", "subject": "group:eng"},
    ]
    groups = [
        {"org": "acme", "group_id": "eng", "members": ["carol"]},
        {"org": "acme", "group_id": "ops", "members": ["dan"]},
    ]
    selected, group_ids = select_namespaces(rows, grants, groups, ["team"])
    assert selected == {"acme": ["alice", "bob", "carol", "team"]}
    assert group_ids == {"acme": ["eng"]}
    selected, _ = select_namespaces(rows, grants, groups, None)
    assert selected == {"acme": ["alice", "bob", "carol", "dan", "team"]}
