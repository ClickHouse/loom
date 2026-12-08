"""The finding counts of the curator's scheduled pass against a live Loom + ClickHouse:
a pass stores, for its namespace and UTC day, the counts `namespace.audit`,
`namespace.validate` and `namespace.worklist` answer an admin at their default inputs;
a later pass of the day replaces the day's row; two writers of one day leave one row,
the later pass's; a pass stopped before it stored leaves none and the next pass stores
its own; and a tick over twenty namespaces stores twenty rows.

The tick runs in-process, as the supervisor would call it, on the store the server
under test writes to, and the ops are called over HTTP as the org's admin. The table is
read through `ch_client`, since no op serves it.
"""

from __future__ import annotations

import asyncio
import functools
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.memory.app import finding_counts
from server.memory.domain import curator as codes
from server.memory.domain.finding_counts import Counts
from server.memory.domain.worklist import KINDS
from server.memory.store import finding_counts as counts_store
from server.memory.workers import curator as worker
from server.workers import pass_context
from tests.integration._resources import past_rate_limit
from tests.integration.test_curator_pass import OWNER, _Org, _propose

pytestmark = pytest.mark.asyncio

_COLUMNS = (
    "day",
    "version",
    "counts",
    "severity",
    "rule_versions",
    "rules_run",
    "rules_skipped",
    "complete",
)


@pytest.fixture
async def org(control_plane_url: str, mint_test_token: Any):
    """A fresh org over HTTP, with the in-process client the tick reads through."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
            yield _Org(client, mint_test_token)
    finally:
        await ch.disconnect()


def _rows(ch_client: Any, org: _Org, namespace: str) -> list[dict[str, Any]]:
    """The namespace's rows as a read of a day finds them: the newest version of each
    day, oldest day first."""
    found = ch_client.query(
        f"SELECT {', '.join(_COLUMNS)}, computed_at FROM loom.namespace_finding_counts FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY day",
        parameters={"org": org.org, "ns": namespace},
    )
    return [dict(zip(found.column_names, row, strict=True)) for row in found.result_rows]


def _started(row: dict[str, Any]) -> int:
    """The epoch second a pass row's pass started."""
    return int(row["run_id"].removeprefix("cur-"))


def _day(started_s: int) -> Any:
    return datetime.fromtimestamp(started_s, UTC).date()


async def _answers(org: _Org, namespace: str) -> dict[str, Any]:
    """What the three ops answer the org's admin at their default inputs, as a pass
    stores it."""
    audit = await org.call("namespace.audit", namespace=namespace)
    validate = await org.call("namespace.validate", namespace=namespace)
    worklist = await org.call("namespace.worklist", namespace=namespace)
    findings = [(f"audit.{f['code']}", f) for f in audit["findings"]]
    findings += [(f"validate.{f['check']}", f) for f in validate["findings"]]
    kinds = {f"worklist.{k['kind']}": k["total"] for k in worklist["kinds"]}
    rules = {
        f"{source}.{name}"
        for source, report in (("audit", audit), ("validate", validate))
        for name in report["coverage"]["rules_run"]
    }
    skipped = [
        f"{source}.{name}"
        for source, report in (("audit", audit), ("validate", validate))
        for name in report["coverage"]["rules_skipped"]
    ]
    skipped += [
        f"worklist.{n['kind']}" for n in worklist["not_listed"] if n["cause"] == "unavailable"
    ]
    # A kind's rule version is not on the wire: the server's table holds it.
    versions = {f"worklist.{k.kind}": k.rule_version for k in KINDS}
    return {
        "counts": {key: f["count"] for key, f in findings} | kinds,
        "severity": {key: f["severity"] for key, f in findings},
        "rule_versions": {key: f["rule_version"] for key, f in findings}
        | {key: versions[key] for key in kinds},
        "rules_run": sorted(rules | set(kinds)),
        "rules_skipped": sorted(skipped),
        "complete": int(not skipped),
    }


async def _settled(org: _Org, namespace: str) -> dict[str, Any]:
    """The ops' answers once two reads in a row agree: the usage report counts ledger
    rows, which the server writes a moment after the call they record."""
    last = await _answers(org, namespace)
    for _ in range(20):
        await asyncio.sleep(0.5)
        now = await _answers(org, namespace)
        if now == last:
            return now
        last = now
    raise AssertionError(f"the reports of {namespace} did not settle: {last}")


def _as_stored(row: dict[str, Any]) -> dict[str, Any]:
    """A stored row in the shape of `_answers`."""
    return {
        "counts": dict(row["counts"]),
        "severity": dict(row["severity"]),
        "rule_versions": dict(row["rule_versions"]),
        "rules_run": sorted(row["rules_run"]),
        "rules_skipped": sorted(row["rules_skipped"]),
        "complete": row["complete"],
    }


async def _after(started_s: int) -> None:
    """Wait for the clock second after `started_s`: a row is abandoned by whole seconds
    of its age, so the wait is for that instant of the clock and no longer."""
    await asyncio.sleep(max(0.0, started_s + 1.01 - time.time()))


async def test_the_stored_counts_equal_the_ops_answers_at_their_default_inputs(
    org: _Org, ch_client: Any
) -> None:
    """Fails when the pass runs a report at other inputs than the op's defaults, reads
    the worklist below admin, drops or renames a code, or stores a row under another
    namespace or day: a stored count would not be the number a person gets from the
    op."""
    team, other = await org.namespace("findings"), await org.namespace("findings")
    for n in range(3):
        await org.call(
            "memory.set",
            namespace=team,
            agent="bot",
            memory_key=f"fact-{n}",
            value=f"The deploy window of service {n} opens on Tuesday.",
        )
    await _propose(org, team, "deploy-freeze", "Deploys stop on the last day of a quarter.")
    await _propose(org, team, "review-rule", "Every deploy waits for a second review.")
    await _settled(org, team)

    began = int(time.time())
    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["findings_stored"] is True
    (stored,) = _rows(ch_client, org, team)
    assert (stored["day"], stored["version"]) == (_day(_started(row)), _started(row))
    assert began <= stored["version"] <= int(time.time())
    assert stored["computed_at"].replace(tzinfo=UTC).timestamp() >= began

    expected = await _settled(org, team)
    assert _as_stored(stored) == expected
    # The seeded namespace is not an empty one: each source is there, and what waits is
    # counted.
    assert {key.split(".")[0] for key in stored["counts"]} == {"audit", "validate", "worklist"}
    assert stored["counts"]["worklist.proposal"] == 2
    assert len(stored["counts"]) > 10 and all(v >= 0 for v in stored["counts"].values())
    # The pass row holds none of the counts.
    assert not any(key in row["metadata"]["counts"] for key in stored["counts"])

    # The other namespace's row is its own: nothing waits in it.
    (empty,) = _rows(ch_client, org, other)
    assert empty["counts"]["worklist.proposal"] == 0
    assert _as_stored(empty) == await _settled(org, other)


async def test_a_second_pass_on_the_same_day_replaces_the_days_row(
    org: _Org, ch_client: Any
) -> None:
    """Fails when a later pass of a day leaves the earlier pass's counts as the day's
    row, or adds a second row for the day: a read of the day would find stale counts,
    or two answers."""
    team = await org.namespace("findings")
    assert (await worker.run_pass())["failed"] == 0
    (first,) = await org.passes(team)
    (before,) = _rows(ch_client, org, team)
    assert before["counts"]["worklist.proposal"] == 0

    await _propose(org, team, "deploy-freeze", "Deploys stop on the last day of a quarter.")
    # Set to `assist`, the namespace is due at the next tick, inside the cadence. With
    # no guide the pass calls no model.
    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="assist")
    assert (await worker.run_pass())["failed"] == 0
    _, second = await org.passes(team)
    assert (second["metadata"]["mode"], second["metadata"]["outcome"]) == ("assist", "ok")
    assert second["metadata"]["findings_stored"] is True

    rows = _rows(ch_client, org, team)
    # One row a day: two when the passes fell either side of midnight UTC.
    assert [r["day"] for r in rows] == sorted({_day(_started(first)), _day(_started(second))})
    newest = rows[-1]
    assert newest["version"] == _started(second) > _started(first)
    assert newest["counts"]["worklist.proposal"] == 1


async def test_two_replicas_storing_one_day_leave_one_row(org: _Org, ch_client: Any) -> None:
    """Fails when the day's row is the last one written and not the later pass's: two
    replicas whose inserts land out of order would leave the older pass's counts. Both
    orders are written, each for its own namespace, and each write is repeated."""
    started = int(time.time())
    at = datetime.fromtimestamp(started, UTC).replace(tzinfo=None)
    older = Counts(
        {"worklist.proposal": 1}, {}, {"worklist.proposal": 1}, ["worklist.proposal"], []
    )
    newer = Counts(
        {"worklist.proposal": 2}, {}, {"worklist.proposal": 1}, ["worklist.proposal"], []
    )
    in_order, out_of_order = f"team-{uuid.uuid4().hex[:8]}", f"team-{uuid.uuid4().hex[:8]}"
    for namespace, passes in (
        (in_order, [(started, older), (started + 1, newer)]),
        (out_of_order, [(started + 1, newer), (started, older)]),
    ):
        for started_s, counts in passes:
            # The same pass stored twice, at once, is one row.
            await asyncio.gather(
                counts_store.store(org.org, namespace, started_s, at, counts),
                counts_store.store(org.org, namespace, started_s, at, counts),
            )
    for namespace in (in_order, out_of_order):
        (row,) = _rows(ch_client, org, namespace)
        assert (row["version"], dict(row["counts"])) == (started + 1, {"worklist.proposal": 2})
        assert row["day"] == _day(started + 1)


async def test_a_pass_stopped_after_computing_stores_on_the_next_pass(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass the supervisor stopped after its reports still writes the
    table, or when the pass that follows it stores nothing: a stopped pass may no
    longer hold its lease, and the day would be left without counts."""
    team = await org.namespace("findings")
    reports = finding_counts.reports
    computed: list[Counts] = []

    async def stopped_after(o: str, namespace: str) -> Counts:
        found = await reports(o, namespace)
        if (o, namespace) == (org.org, team):
            computed.append(found)
            raise pass_context.PassStopped
        return found

    with monkeypatch.context() as m:
        m.setattr(finding_counts, "reports", stopped_after)
        with pytest.raises(pass_context.PassStopped):
            await worker.run_pass()
    (dead,) = await org.passes(team)
    assert dead["status"] == "active" and len(computed) == 1
    assert _rows(ch_client, org, team) == []

    # The next tick closes the dead pass and runs the namespace's pass again.
    monkeypatch.setattr(codes, "PASS_ABANDONED_SECONDS", 0)
    await _after(_started(dead))
    assert (await worker.run_pass())["failed"] == 0
    closed, again = await org.passes(team)
    assert (closed["status"], closed["metadata"]["outcome"]) == ("failed", "abandoned")
    assert closed["metadata"]["findings_stored"] is False
    assert (again["status"], again["metadata"]["findings_stored"]) == ("completed", True)
    (row,) = _rows(ch_client, org, team)
    assert row["version"] == _started(again)
    assert dict(row["counts"]) == computed[0].counts


async def test_twenty_namespaces_in_one_tick_store_twenty_rows(org: _Org, ch_client: Any) -> None:
    """Fails when a tick over many namespaces stores a row for only some of them, or a
    pass with its three reports no longer fits the time a pass has."""
    names = [f"team-{uuid.uuid4().hex[:8]}" for _ in range(20)]
    for name in names:
        registered = await past_rate_limit(
            functools.partial(
                org.client.post,
                "/v1/namespace.register",
                json={
                    "org": org.org,
                    "namespace": name,
                    "owner_email": OWNER,
                    "curator_mode": "findings",
                },
                headers={"Authorization": f"Bearer {org.token}"},
            )
        )
        assert registered.status_code == 200, registered.text[:400]
    done = await worker.run_pass()
    assert done["failed"] == 0 and done["passes"] >= len(names), done
    for name in names:
        (row,) = await org.passes(name)
        meta = row["metadata"]
        assert (row["status"], meta["outcome"], meta["findings_stored"]) == (
            "completed",
            "ok",
            True,
        )
        assert meta["duration_ms"] < codes.PASS_SECONDS * 1000
        (stored,) = _rows(ch_client, org, name)
        assert stored["version"] == _started(row)
        # Each report answered inside its bound: none is skipped by its source name.
        assert not {"audit", "validate", "worklist"} & set(stored["rules_skipped"])
        assert {key.split(".")[0] for key in stored["counts"]} == {"audit", "validate", "worklist"}
