"""Copy rules against a running server and a real table: a rule is saved, listed,
enabled, revised and deleted over HTTP and through `loom call` with every stored field
read back, and two people saving one new id at once leave one owner.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._resources import unique_org  # noqa: E402

_ROW = (
    "SELECT * FROM loom.memory_copy_rules FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND rule_id = {rule:String}"
)


def person(org: str, namespaces: list[str], subject: str, role: str = "writer") -> str:
    """A token of a signed-in person, which a copy rule's owner must be."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=[role],
        ttl_seconds=600,
        is_service_account=False,
    )


def post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _stored(ch_client: Any, org: str, namespace: str, rule_id: str) -> dict[str, Any]:
    [row] = ch_client.query(
        _ROW, parameters={"org": org, "ns": namespace, "rule": rule_id}
    ).named_results()
    return dict(row)


def test_a_rule_round_trips_through_http_and_loom_call(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source = f"team-{tag}", f"notes-{tag}"
    alice = person(org, [team, source], "alice")
    reader = mint_test_token(org=org, namespaces=[team], roles=["viewer"], subject="sa:reader")
    scope = {"org": org, "namespace": team}
    conditions = {
        "memory_type": "semantic",
        "key_prefix": "runbook/",
        "tags_all": ["runbook", "approved"],
        "tags_any": ["oncall"],
        "pinned": True,
        "verified": True,
        "updated_within_days": 30,
        "agent": "notes-writer",
    }
    stored_conditions = {**conditions, "tags_all": ["approved", "runbook"]}
    rule = {"rule_id": "runbooks", "from_namespace": source, "conditions": conditions}

    def loom_call(op: str, *args: str) -> dict[str, Any]:
        capsys.readouterr()
        argv = ["call", op, *args, "--org", org, "--namespace", team]
        assert cli.main([*argv, "--server", control_plane_url]) == 0
        return dict(json.loads(capsys.readouterr().out))

    saved = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    first = saved["rule"]
    assert saved["revised"] is True
    assert {k: v for k, v in first.items() if k not in ("created_at", "updated_at")} == {
        "rule_id": "runbooks",
        "from_namespace": source,
        "conditions": stored_conditions,
        "enabled": False,
        "revision": 1,
        "owner": "alice",
        "readable": True,
    }
    assert first["created_at"] == first["updated_at"]
    row = _stored(ch_client, org, team, "runbooks")
    assert {k: row[k] for k in row if k not in ("created_at", "updated_at", "version")} == {
        "org": org,
        "namespace": team,
        "rule_id": "runbooks",
        "revision": 1,
        "owner": "alice",
        "enabled": False,
        "from_namespace": source,
        "conditions": json.dumps(stored_conditions, sort_keys=True, separators=(",", ":")),
        "tombstoned_at": None,
    }
    assert row["version"] > 0 and row["created_at"] == row["updated_at"]

    # A viewer of the destination lists it, source and owner included; the CLI agrees.
    assert ok(control_plane_url, reader, "memory.copy_rule.list", scope) == {"rules": [first]}
    monkeypatch.setenv("LOOM_API_KEY", alice)
    assert loom_call("memory.copy_rule.list", "rule_id=runbooks") == {"rules": [first]}
    assert loom_call("memory.copy_rule.list", "rule_id=absent") == {"rules": []}

    # Enabling keeps the revision; changed conditions raise it; an identical body writes nothing.
    enabled = loom_call(
        "memory.copy_rule.set",
        "rule_id=runbooks",
        f"from_namespace={source}",
        f"conditions:={json.dumps(conditions)}",
        "enabled:=true",
    )
    assert (enabled["revised"], enabled["rule"]["revision"], enabled["rule"]["enabled"]) == (
        False,
        1,
        True,
    )
    assert enabled["rule"]["created_at"] == first["created_at"]
    version = _stored(ch_client, org, team, "runbooks")["version"]
    again = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule, "enabled": True})
    assert again == enabled
    assert _stored(ch_client, org, team, "runbooks")["version"] == version
    narrower = {"key_prefix": "runbook/db/"}
    revised = ok(
        control_plane_url,
        alice,
        "memory.copy_rule.set",
        {**scope, **rule, "conditions": narrower, "enabled": True},
    )
    assert (revised["revised"], revised["rule"]["revision"]) == (True, 2)
    assert revised["rule"]["conditions"] == narrower
    assert revised["rule"]["created_at"] == first["created_at"]
    row = _stored(ch_client, org, team, "runbooks")
    assert (row["revision"], row["enabled"], row["conditions"]) == (
        2,
        True,
        '{"key_prefix":"runbook/db/"}',
    )

    # A viewer cannot delete; the owner can, once.
    by_id = {**scope, "rule_id": "runbooks"}
    refused = post(control_plane_url, reader, "memory.copy_rule.delete", by_id)
    assert refused.status_code == 403, refused.text
    assert loom_call("memory.copy_rule.delete", "rule_id=runbooks") == {
        "rule_id": "runbooks",
        "deleted": True,
    }
    assert ok(control_plane_url, reader, "memory.copy_rule.list", scope) == {"rules": []}
    tombstone = _stored(ch_client, org, team, "runbooks")
    assert tombstone["tombstoned_at"] is not None
    assert (tombstone["revision"], tombstone["owner"], tombstone["from_namespace"]) == (
        2,
        "alice",
        source,
    )
    gone = ok(control_plane_url, alice, "memory.copy_rule.delete", by_id)
    assert gone == {"rule_id": "runbooks", "deleted": False}
    missing = post(control_plane_url, alice, "memory.copy_rule.delete", {**scope, "rule_id": "no"})
    assert (missing.status_code, missing.json()["detail"]["code"]) == (404, "RESOURCE_NOT_FOUND")
    # Saved again, the id starts above the deleted rule's revision.
    anew = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    assert (anew["rule"]["revision"], anew["rule"]["enabled"], anew["revised"]) == (3, False, True)


def test_a_rule_needs_a_person_who_reads_its_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A service account, a caller with no token and a person who cannot read the
    source store nothing, and a source that does not exist answers as an unreadable one."""
    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source, private = f"team-{tag}", f"notes-{tag}", f"private-{tag}"
    scope = {"org": org, "namespace": team}
    rule = {"rule_id": "runbooks", "from_namespace": source, "conditions": {"pinned": True}}
    alice = person(org, [team, source], "alice")
    robot = mint_test_token(org=org, namespaces=[team, source], roles=["writer"], subject="sa:bot")
    owner = mint_test_token(org=org, namespaces=[private], roles=["writer"], subject="sa:owner")
    fact = {"agent": "w", "memory_key": "k", "value": "the private namespace holds a row"}
    ok(control_plane_url, owner, "memory.set", {"org": org, "namespace": private, **fact})

    def code(r: httpx.Response) -> tuple[int, str]:
        return r.status_code, r.json()["detail"]["code"]

    by_robot = post(control_plane_url, robot, "memory.copy_rule.set", {**scope, **rule})
    assert code(by_robot) == (403, "AUTH_INSUFFICIENT"), by_robot.text
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        signed_out = c.post("/v1/memory.copy_rule.set", json={**scope, **rule})
    assert signed_out.status_code in (401, 403), signed_out.text
    answers = {}
    for name in (private, f"absent-{tag}"):
        r = post(
            control_plane_url,
            alice,
            "memory.copy_rule.set",
            {**scope, **rule, "from_namespace": name},
        )
        assert code(r) == (403, "AUTH_INSUFFICIENT"), r.text
        answers[name] = r.json()["detail"]["message"].replace(name, "<source>")
    assert len(set(answers.values())) == 1, answers
    for bad in ({"colour": "x"}, {}, {"agent": "a"}, {"memory_type": "profile"}):
        r = post(
            control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule, "conditions": bad}
        )
        assert code(r) == (422, "VALIDATION_FAILED"), r.text
    # The refusals stored nothing; a save that lands is the only row.
    ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    rows = ch_client.query(
        "SELECT rule_id, owner FROM loom.memory_copy_rules WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert rows == [("runbooks", "alice")]


def test_two_saves_of_one_new_id_leave_one_owner(control_plane_url: str, ch_client: Any) -> None:
    """Two people save one new rule id at the same moment, eight times. Each round
    ends with one live rule that is one caller's whole body, and the other caller is
    refused: 403 once the first row is stored, or 503 when the claim was not free in time."""
    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source = f"team-{tag}", f"notes-{tag}"
    scope = {"org": org, "namespace": team}
    callers = {
        "alice": (person(org, [team, source], "alice"), {"tags_all": ["alice"]}, True),
        "bob": (person(org, [team, source], "bob"), {"key_prefix": "bob/"}, False),
    }
    for n in range(8):
        rule_id, start = f"shared-{n}", Barrier(len(callers))

        def save(who: str, rule_id: str = rule_id, start: Barrier = start) -> httpx.Response:
            token, conditions, enabled = callers[who]
            body = {"rule_id": rule_id, "from_namespace": source, "conditions": conditions}
            start.wait(timeout=30)
            return post(
                control_plane_url,
                token,
                "memory.copy_rule.set",
                {**scope, **body, "enabled": enabled},
            )

        with ThreadPoolExecutor(max_workers=len(callers)) as pool:
            answers = dict(zip(callers, pool.map(save, callers), strict=True))
        statuses = {who: r.status_code for who, r in answers.items()}
        winners = [who for who, status in statuses.items() if status == 200]
        assert len(winners) == 1, f"round {n}: {statuses}"
        [winner] = winners
        loser = next(who for who in callers if who != winner)
        assert statuses[loser] in (403, 503), f"round {n}: {answers[loser].text}"
        listed = ok(
            control_plane_url,
            callers[loser][0],
            "memory.copy_rule.list",
            {**scope, "rule_id": rule_id},
        )
        [live] = listed["rules"]
        _, conditions, enabled = callers[winner]
        assert (live["owner"], live["revision"], live["conditions"], live["enabled"]) == (
            winner,
            1,
            conditions,
            enabled,
        ), f"round {n}: {live}"
        assert live == answers[winner].json()["rule"]
        versions = ch_client.query(
            "SELECT count() FROM loom.memory_copy_rules WHERE org = {org:String} "
            "AND namespace = {ns:String} AND rule_id = {rule:String}",
            parameters={"org": org, "ns": team, "rule": rule_id},
        ).result_rows
        assert versions == [(1,)], f"round {n}: the refused save wrote a row"
