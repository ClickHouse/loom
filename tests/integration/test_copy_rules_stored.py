"""Copy rules against a running server and a real table: a rule is saved, listed,
enabled, revised and deleted over HTTP and through `loom call` with every stored field
read back, and two people saving one new id at once leave one owner. A rule's owner
consents to a schedule for the revision the rule is at: the consent is stored, kept by
a pause, and ended by a change of the conditions, a delete, and a row written without
the schedule columns.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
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

from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402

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
        "schedule": None,
        "executed_as": "copy_rule:runbooks@1",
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
        "schedule_hours": 0,
        "schedule_revision": 0,
        "schedule_consented_at": None,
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


# A copy rule's schedule: its owner's consent that the rule runs unattended at one
# revision.

_SCHEDULE = ("schedule_hours", "schedule_revision", "schedule_consented_at")
_NONE = (0, 0, None)


class _Rule:
    """A fresh org with a destination and a source, `alice` who writes both, and her
    rule `runbooks`, saved enabled at revision 1 with no schedule."""

    def __init__(self, base: str, ch: Any) -> None:
        self.base, self.ch, tag = base, ch, uuid.uuid4().hex[:6]
        self.org = unique_org("copy-schedule")
        self.team, self.source = f"team-{tag}", f"notes-{tag}"
        self.alice = person(self.org, [self.team, self.source], "alice")
        self.scope = {"org": self.org, "namespace": self.team}
        self.body = {
            **self.scope,
            "rule_id": "runbooks",
            "from_namespace": self.source,
            "conditions": {"key_prefix": "runbook/"},
            "enabled": True,
        }
        first = self.saved()
        assert (first["revised"], first["rule"]["revision"]) == (True, 1)
        assert first["rule"]["schedule"] is None and self.schedule() == _NONE

    def save(self, token: str | None = None, **over: Any) -> httpx.Response:
        return post(self.base, token or self.alice, "memory.copy_rule.set", {**self.body, **over})

    def saved(self, **over: Any) -> dict[str, Any]:
        r = self.save(**over)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def consented(self, hours: int = 24, revision: int = 1) -> dict[str, Any]:
        """The schedule the rule lists after a consent to `revision`."""
        saved = self.saved(schedule_hours=hours, schedule_revision=revision)
        assert saved["revised"] is False
        return dict(saved["rule"]["schedule"])

    def stored(self) -> dict[str, Any]:
        """The rule's newest row, whole. Each save that writes stores a higher
        `version`, so two equal reads are a save that wrote nothing."""
        return _stored(self.ch, self.org, self.team, "runbooks")

    def schedule(self) -> tuple[Any, ...]:
        """The three stored schedule columns."""
        row = self.stored()
        return tuple(row[name] for name in _SCHEDULE)

    def listed(self, token: str | None = None) -> dict[str, Any]:
        ask = {**self.scope, "rule_id": "runbooks"}
        [rule] = ok(self.base, token or self.alice, "memory.copy_rule.list", ask)["rules"]
        return dict(rule)

    def refused(self, r: httpx.Response, status: int, code: str) -> str:
        """`r` is the refusal named and the rule's rows are the ones stored before it;
        the refusal's message."""
        assert (r.status_code, r.json()["detail"]["code"]) == (status, code), r.text
        return str(r.json()["detail"]["message"])


def test_a_consent_on_an_unchanged_rule_is_stored_and_listed_live(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    before = rule.stored()
    saved = rule.saved(schedule_hours=24, schedule_revision=1)
    # The conditions did not change, so no revision was stored: the consent was.
    assert saved["revised"] is False
    schedule = saved["rule"]["schedule"]
    assert {k: v for k, v in schedule.items() if k != "consented_at"} == {
        "every_hours": 24,
        "revision": 1,
        "live": True,
    }
    row = rule.stored()
    assert {k: row[k] for k in row if k not in ("updated_at", "version", *_SCHEDULE[2:])} == {
        "org": rule.org,
        "namespace": rule.team,
        "rule_id": "runbooks",
        "revision": 1,
        "owner": "alice",
        "enabled": True,
        "from_namespace": rule.source,
        "conditions": '{"key_prefix":"runbook/"}',
        "created_at": before["created_at"],
        "tombstoned_at": None,
        "schedule_hours": 24,
        "schedule_revision": 1,
    }
    # The consent's time is the save's.
    assert row["schedule_consented_at"] == row["updated_at"] > before["updated_at"]
    assert row["version"] > before["version"]
    # A viewer of the destination lists it with its schedule.
    reader = mint_test_token(
        org=rule.org, namespaces=[rule.team], roles=["viewer"], subject="sa:reader"
    )
    assert rule.listed(reader) == saved["rule"] == rule.listed()


def test_the_same_consent_sent_twice_writes_one_row_and_keeps_consented_at(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    first = rule.saved(schedule_hours=24, schedule_revision=1)
    stored = rule.stored()
    again = rule.saved(schedule_hours=24, schedule_revision=1)
    assert again == first
    assert rule.stored() == stored
    # Another interval is another consent, with its own time.
    assert rule.consented(hours=48)["every_hours"] == 48
    longer = rule.stored()
    assert longer["version"] > stored["version"]
    assert longer["schedule_consented_at"] > stored["schedule_consented_at"]


def test_a_schedule_for_another_revision_is_refused(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    for revision in (2, 7):
        message = rule.refused(
            rule.save(schedule_hours=24, schedule_revision=revision), 409, "PRECONDITION_FAILED"
        )
        assert message == "the rule is at revision 1: preview that revision and consent to it"
    # A body without the revision, or with a revision and no interval, is refused whole.
    for fields in ({"schedule_hours": 24}, {"schedule_revision": 1}, {"schedule_hours": 721}):
        rule.refused(rule.save(**fields), 422, "VALIDATION_FAILED")
    assert rule.stored() == stored


def test_a_save_that_changes_the_conditions_cannot_carry_a_consent(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    # The body names the revision its own change would create.
    r = rule.save(conditions={"pinned": True}, schedule_hours=24, schedule_revision=2)
    message = rule.refused(r, 409, "PRECONDITION_FAILED")
    assert message == (
        "revision 2 is not stored: save the rule without a schedule, "
        "preview revision 2, then consent to it"
    )
    assert rule.stored() == stored
    assert rule.listed()["conditions"] == {"key_prefix": "runbook/"}
    # So is the first save of a rule.
    r = rule.save(rule_id="another", schedule_hours=24, schedule_revision=1)
    assert "revision 1 is not stored" in rule.refused(r, 409, "PRECONDITION_FAILED")
    listed = ok(control_plane_url, rule.alice, "memory.copy_rule.list", rule.scope)["rules"]
    assert [r["rule_id"] for r in listed] == ["runbooks"]


def test_changing_the_conditions_turns_the_schedule_off(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    assert rule.consented()["live"] is True
    assert rule.listed()["schedule"]["live"] is True and rule.schedule()[:2] == (24, 1)
    changed = rule.saved(conditions={"pinned": True})
    assert (changed["revised"], changed["rule"]["revision"]) == (True, 2)
    assert changed["rule"]["schedule"] is None and rule.listed()["schedule"] is None
    assert rule.schedule() == _NONE
    # The consent to revision 1 does not return with its conditions: they are revision 3.
    back = rule.saved()
    assert (back["rule"]["revision"], back["rule"]["schedule"], rule.schedule()) == (3, None, _NONE)


def test_a_pause_and_resume_keep_the_schedule(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    schedule = rule.consented()
    consented_at = rule.stored()["schedule_consented_at"]
    # Both saves leave the schedule out, as a client that knows no schedule does.
    paused = rule.saved(enabled=False)
    assert paused["rule"]["schedule"] == {**schedule, "live": False}
    assert rule.schedule() == (24, 1, consented_at)
    resumed = rule.saved()
    assert resumed["rule"]["schedule"] == schedule == rule.listed()["schedule"]
    assert rule.schedule() == (24, 1, consented_at)
    assert rule.stored()["enabled"] is True


def test_schedule_hours_zero_turns_it_off(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    rule.consented()
    off = rule.saved(schedule_hours=0)
    assert (off["revised"], off["rule"]["revision"], off["rule"]["schedule"]) == (False, 1, None)
    assert rule.schedule() == _NONE and rule.listed()["schedule"] is None
    # With no schedule stored, turning it off again writes nothing.
    stored = rule.stored()
    rule.saved(schedule_hours=0)
    assert rule.stored() == stored


def test_a_delete_clears_the_schedule_and_a_rule_saved_again_has_none(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    rule.consented()
    by_id = {**rule.scope, "rule_id": "runbooks"}
    assert ok(control_plane_url, rule.alice, "memory.copy_rule.delete", by_id)["deleted"]
    tombstone = rule.stored()
    assert tombstone["tombstoned_at"] is not None and tombstone["revision"] == 1
    assert rule.schedule() == _NONE
    anew = rule.saved()
    assert (anew["revised"], anew["rule"]["revision"], anew["rule"]["schedule"]) == (True, 2, None)
    assert rule.schedule() == _NONE


def test_a_row_written_without_the_columns_reads_as_no_schedule(
    control_plane_url: str, ch_client: Any
) -> None:
    """A build one release behind writes a rule's whole row with its own column list.
    Its pause over a scheduled rule stores the columns' defaults: no schedule."""
    rule = _Rule(control_plane_url, ch_client)
    rule.consented()
    row = rule.stored()
    earlier = [name for name in row if name not in _SCHEDULE]
    ch_client.insert(
        "loom.memory_copy_rules",
        [[{**row, "enabled": False, "version": row["version"] + 1}[name] for name in earlier]],
        column_names=earlier,
    )
    assert rule.schedule() == _NONE
    listed = rule.listed()
    assert (listed["enabled"], listed["schedule"]) == (False, None)
    # Enabling the rule again does not bring the schedule back.
    assert rule.saved()["rule"]["schedule"] is None and rule.schedule() == _NONE


def test_a_service_account_cannot_consent(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    robot = mint_test_token(
        org=rule.org, namespaces=[rule.team, rule.source], roles=["admin"], subject="sa:bot"
    )
    r = rule.save(robot, schedule_hours=24, schedule_revision=1)
    assert rule.refused(r, 403, "AUTH_INSUFFICIENT") == "a person saves a copy rule"
    # Nor does another person: the consent is the owner's.
    bob = person(rule.org, [rule.team, rule.source], "bob")
    r = rule.save(bob, schedule_hours=24, schedule_revision=1)
    assert rule.refused(r, 403, "AUTH_INSUFFICIENT") == "another person owns this copy rule"
    assert rule.stored() == stored


def test_the_list_names_what_executes_the_rule(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    assert rule.listed()["executed_as"] == "copy_rule:runbooks@1"
    changed = rule.saved(conditions={"pinned": True})
    assert changed["rule"]["executed_as"] == "copy_rule:runbooks@2" == rule.listed()["executed_as"]


async def test_a_conditions_change_and_a_consent_sent_at_once_never_leave_a_live_schedule_at_an_unseen_revision(
    control_plane_url: str, ch_client: Any
) -> None:
    """Twenty rounds of two saves of one rule sent together: one changes the conditions,
    the other consents to the revision the rule was at, with the conditions it had. The
    saves are ordered by the namespace's claim. Whichever lands first, the rule ends at
    the new revision with no schedule: the consent named the revision before it."""
    rule = _Rule(control_plane_url, ch_client)
    headers = {"Authorization": f"Bearer {rule.alice}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:

        async def save(body: dict[str, Any]) -> httpx.Response:
            return await past_rate_limit(
                lambda: c.post("/v1/memory.copy_rule.set", json=body, headers=headers)
            )

        was = rule.body
        for n in range(20):
            revision = n + 1
            change = {**rule.body, "conditions": {"key_prefix": f"round-{n}/"}}
            consent = {**was, "schedule_hours": 24, "schedule_revision": revision}
            changed, consented = await asyncio.gather(save(change), save(consent))
            # A save that did not get the claim in time is sent again, alone.
            if changed.status_code == 503:
                changed = await save(change)
            assert changed.status_code == 200, f"round {n}: {changed.text}"
            assert consented.status_code in (200, 409, 503), f"round {n}: {consented.text}"
            if consented.status_code == 200:
                # It landed first, on the revision it named.
                answer = consented.json()["rule"]
                assert (answer["revision"], answer["schedule"]["revision"]) == (revision, revision)
            row = rule.stored()
            assert row["revision"] == revision + 1, f"round {n}: {row}"
            assert rule.schedule() == _NONE, f"round {n}: a schedule at an unseen revision"
            assert rule.listed()["schedule"] is None
            was = change
