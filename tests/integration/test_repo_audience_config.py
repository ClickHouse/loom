"""Operator entries' audience grants against a real ClickHouse: each process's configuration
step (`audience_config.apply_once`) with the real fleet lease, account claim, audit log,
governed write and governance outbox; what it reports; and the op's refusal of a value an
entry owns, over HTTP on a server that requires a token.

A process is its LOOM_CODE_REPOS_JSON and LOOM_CONFIG_GENERATION. `_Process.boot` sets both
and starts the step as a process that just started would, with no entry decided and no
drift noted, so processes with different configurations run in turn, or two at once, in
this test process: a second server process cannot be started on the in-process suite.
Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from server.cli import doctor
from server.code.app.index import audience_config
from server.code.domain.audience import entry_digest
from server.code.store.index import code_repo_audience
from server.core.ch import get_client
from server.settings import settings
from tests.integration import test_branch_inheritance_set as inheritance_set
from tests.integration.test_branch_inheritance_set import Suite

# A fresh org served in this process with sign-in required and the journal store on.
suite = inheritance_set.suite

pytestmark = pytest.mark.asyncio


@dataclass
class _Process:
    """One process's configuration: its generation and each namespace's `audience_grants`
    (None: the entry sets no key)."""

    org: str
    generation: int
    grants: dict[str, list[str] | None]

    def boot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        entries = [
            {
                "org": self.org,
                "namespace": ns,
                "repo": f"acme/{ns}",
                "indexer": "external",
                **({} if value is None else {"audience_grants": value}),
            }
            for ns, value in self.grants.items()
        ]
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
        monkeypatch.setattr(settings, "config_generation", self.generation)
        audience_config.reset_for_tests()

    async def apply(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.boot(monkeypatch)
        await audience_config.apply_once()


def _namespace() -> str:
    return f"code-app-{uuid.uuid4().hex[:6]}"


async def _row(org: str, namespace: str) -> dict[str, Any]:
    row = await code_repo_audience.read_one(org, namespace)
    assert row is not None
    return row


async def _audits(org: str, namespace: str) -> list[tuple[str, dict[str, Any]]]:
    """(actor, subject) of each audit row of a configuration change on `namespace`."""
    rows = await get_client().query_all(
        "SELECT actor, subject FROM loom.audit_log "
        "WHERE org = {org:String} AND namespace = {ns:String} AND event_type = {event:String} "
        "ORDER BY ts",
        params={"org": org, "ns": namespace, "event": audience_config.EVENT},
    )
    return [(str(r["actor"]), json.loads(r["subject"])) for r in rows]


async def _records(org: str, namespace: str) -> list[str]:
    """The effect of each governance record of the audience table on `namespace`."""
    rows = await get_client().query_all(
        "SELECT effect FROM loom.governance_outbox "
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'code_repo_audience' "
        "ORDER BY committed_at",
        params={"org": org, "ns": namespace},
    )
    return [str(r["effect"]) for r in rows]


async def test_two_processes_at_once_apply_a_change_once(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two processes that start together with one newer configuration both
    write it, audit it or journal it, or when the one that found the lease held writes it
    again at its next registry read."""
    ns = _namespace()
    process = _Process(suite.org, 2, {ns: ["group:h"]})
    process.boot(monkeypatch)
    await asyncio.gather(audience_config.apply_once(), audience_config.apply_once())
    await process.apply(monkeypatch)

    row = await _row(suite.org, ns)
    assert (row["audience_grants"], row["source"], int(row["config_generation"])) == (
        ["group:h"],
        "config",
        2,
    )
    assert row["config_digest"] == entry_digest(suite.org, ns, ("group:h",))
    ((actor, subject),) = await _audits(suite.org, ns)
    assert actor == audience_config.ACTOR
    assert (subject["from"], subject["to"], subject["generation"]) == ([], ["group:h"], 2)
    assert await _records(suite.org, ns) == ["widening"]
    assert not audience_config.drift()


async def test_each_change_is_audited_once_and_an_older_process_writes_nothing(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A→B→A→B at generations 1 to 4. Fails when a change is not audited and journalled
    once with what it replaced, when two changes to one value share a change id, or when
    a process of an older generation, started again after a newer one applied, takes the
    row back."""
    ns = _namespace()
    values = (["group:a"], ["group:b"], ["group:a"], ["group:b"])
    for generation, value in enumerate(values, start=1):
        await _Process(suite.org, generation, {ns: value}).apply(monkeypatch)
        await _Process(suite.org, generation, {ns: value}).apply(monkeypatch)

    audits = await _audits(suite.org, ns)
    assert [(s["from"], s["to"], s["generation"]) for _, s in audits] == [
        ([], ["group:a"], 1),
        (["group:a"], ["group:b"], 2),
        (["group:b"], ["group:a"], 3),
        (["group:a"], ["group:b"], 4),
    ]
    assert len({s["change"] for _, s in audits}) == 4
    assert {actor for actor, _ in audits} == {audience_config.ACTOR}
    assert (await _records(suite.org, ns)).count("widening") == 4

    await _Process(suite.org, 2, {ns: ["group:a", "public"]}).apply(monkeypatch)
    row = await _row(suite.org, ns)
    assert (row["audience_grants"], int(row["config_generation"])) == (["group:b"], 4)
    assert len(await _audits(suite.org, ns)) == 4
    assert not audience_config.drift()


async def test_a_change_without_a_new_generation_only_narrows_and_is_reported(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes at generation 5, the first naming `public` too. Fails when the second
    does not narrow the stored row to what both allow, when it does not report the drift
    (readiness and `loom doctor`), or when the first, started again, adds `public` back."""
    ns = _namespace()
    wide = _Process(suite.org, 5, {ns: ["group:h", "public"]})
    narrow = _Process(suite.org, 5, {ns: ["group:h"]})
    await wide.apply(monkeypatch)
    await narrow.apply(monkeypatch)

    row = await _row(suite.org, ns)
    assert (row["audience_grants"], int(row["config_generation"])) == (["group:h"], 5)
    assert audience_config.drift() == [f"{suite.org}/{ns}"]
    ready = audience_config.readiness_check()
    assert not ready.ok and "configuration changed without a new generation" in ready.reason
    name, grade, detail = doctor._doctor_repo_audience_check(settings)
    assert (name, grade) == ("repo_audience_config", doctor.WARN)
    assert ns in detail

    await wide.apply(monkeypatch)
    assert (await _row(suite.org, ns))["audience_grants"] == ["group:h"]
    assert [s["to"] for _, s in await _audits(suite.org, ns)] == [
        ["group:h", "public"],
        ["group:h"],
    ]


async def test_a_released_key_hands_the_value_back_to_the_maintainers(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry that stops setting `audience_grants` leaves its value stored as
    the configuration's, so no maintainer could change it, or keeps serving it."""
    ns = _namespace()
    await _Process(suite.org, 3, {ns: ["group:h"]}).apply(monkeypatch)
    await _Process(suite.org, 4, {ns: None}).apply(monkeypatch)
    row = await _row(suite.org, ns)
    assert (row["audience_grants"], row["source"], int(row["config_generation"])) == (
        [],
        "op",
        4,
    )
    assert await _records(suite.org, ns) == ["widening", "restrictive"]


async def test_a_value_an_entry_owns_is_listed_as_its_own_and_refused_to_the_op(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repos` does not show an entry's value as the configuration's, or
    when `code.repo.set_access` changes it instead of refusing with 409 naming the
    entry."""
    from server.code.app.index import repo_registry
    from server.code.app.index.registry import insert_first_row

    ns = _namespace()
    await _Process(suite.org, 1, {ns: ["group:h"]}).apply(monkeypatch)
    await insert_first_row(
        get_client(),
        org=suite.org,
        namespace=ns,
        description=f"acme/{ns} @ main",
        restricted=False,
        join_policy="approval",
    )
    await repo_registry.read_registry()
    await suite.grant(ns, "dana", "admin")
    dana = suite.token("dana", [ns], ["admin"])

    listed = await suite.client.post(
        "/v1/code.repos", json={"org": suite.org}, headers={"Authorization": f"Bearer {dana}"}
    )
    assert listed.status_code == 200, listed.text[:400]
    (repo,) = [r for r in listed.json()["repos"] if r["namespace"] == ns]
    assert (repo["audience_grants"], repo["audience_grants_source"]) == (["group:h"], "config")

    refused = await suite.call(dana, ns, audience_grants=["group:g"])
    assert refused.status_code == 409, refused.text[:400]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == (
        "PRECONDITION_FAILED",
        "audience_grants_entry_owned",
    )
    assert detail["entry"] == f"{suite.org}/{ns}"
    assert (await _row(suite.org, ns))["audience_grants"] == ["group:h"]


async def test_the_doctor_line_passes_once_the_configuration_is_applied(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom doctor` reads the stored row of an applied configuration as drift."""
    ns = _namespace()
    await _Process(suite.org, 6, {ns: ["group:h"]}).apply(monkeypatch)
    assert doctor._doctor_repo_audience_check(settings)[1] == doctor.PASS
