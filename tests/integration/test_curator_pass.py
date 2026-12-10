"""The curator's scheduled pass against a live Loom + ClickHouse: a namespace whose
mode is `findings` gets one pass a cadence, recorded as a row `run.list` serves; a
namespace whose mode is `off` gets none; two ticks at once over a namespace whose
last pass died leave one completed pass and the dead one closed; and `curator.status`
says whether the pass runs in the namespace, when the next is due and how the newest
ended. A namespace whose mode is `assist` also gets a model's opinion on each pending
proposal a model may be sent, stored in the pass row and served by `curator.status`
while the proposal's content is the one the model read, and the calls are recorded as
the namespace's spend, which `curator.status` shows against the curator's share of the
namespace's daily cost cap. A namespace in `assist` mode without a guide gets no call,
and the `setup` list of `curator.status` says the guide is what it lacks. An `assist`
pass also decides each question people keep asking: one a shared document answers is
counted as `draftable`, one that only a user's own document answers is not, and one a
definition draft claims is left to it; no pass writes a fact for any of them.

The tick runs in-process, as the supervisor would call it, on the store the server
under test writes to. It reads every namespace of the store that set a mode, so each
test asserts on its own org. The mode is set over HTTP; a dead pass's row is planted
through `ch_client`, since no op writes one. An `assist` tick asks a scripted model in
place of the deployment's, so no test calls a provider.

The state depends on the deployment's switch, which a server reads at start and CI's
runs without. `curator.status` is therefore read twice: in-process with the switch on,
as a replica of a deployment that runs the worker answers it, and over HTTP from the
server under test, whose state is the same one with its switch on and `deployment_off`
for every namespace that is on without it.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.knowledge.app import gaps as gaps_app
from server.knowledge.domain.gaps import gap_id, normalize_query
from server.knowledge.workers import knowledge_gaps
from server.memory.api.models_curator import CuratorStatusInput
from server.memory.app import (
    curator_draft_review,
    curator_gates,
    curator_opinions,
    curator_questions,
    curator_status,
    definition_drafts,
)
from server.memory.domain import curator as codes
from server.memory.workers import curator as worker
from server.observability import cost_accumulator
from server.observability.events import get_emitter
from server.settings import settings
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_GOAL,
    PASS_VERSION_BASE,
    is_pass_run_id,
    pass_run_id,
    pass_started_s,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.com"
# What `last_pass` says of the model work and the repeated questions of a pass that
# called no model and decided no question.
NO_MODEL_WORK = {"model": "not_called", "llm_calls": 0, "spend_usd": 0.0, "questions": []}
# The `opinions` section of a namespace where no verdict is served and none is withheld.
NO_OPINIONS: dict[str, Any] = {"items": [], "withheld": [], "unavailable": ""}


class _Org:
    """A fresh org, its admin's token, and the calls a test makes in it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org = unique_org("curator-tick")
        self.token = mint_test_token(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="tick-admin"
        )
        # Reads the deployment's settings, which an org's admin does not.
        self.operator = mint_test_token(org="*", roles=["platform_admin"], subject="tick-operator")

    async def call(self, op: str, **body: Any) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def namespace(self, mode: str) -> str:
        """A new memory namespace of the org, registered with `mode`."""
        name = f"team-{uuid.uuid4().hex[:8]}"
        await self.call("namespace.register", namespace=name, owner_email=OWNER, curator_mode=mode)
        return name

    async def switch_on(self) -> bool:
        """Whether the server under test runs with the deployment's curator switch."""
        r = await self.client.post(
            "/v1/admin/settings.list",
            json={"prefix": "curator_enabled"},
            headers={"Authorization": f"Bearer {self.operator}"},
        )
        assert r.status_code == 200, r.text[:400]
        (row,) = [s for s in r.json()["settings"] if s["name"] == "curator_enabled"]
        return bool(row["value"])

    async def status(self, namespace: str) -> dict[str, Any]:
        """What the server under test answers for the namespace, with the queue's
        counts as its one section."""
        return await self.call("curator.status", namespace=namespace, sections=["proposals"])

    async def passes(self, namespace: str, **filters: Any) -> list[dict[str, Any]]:
        """The pass rows `run.list` serves of the namespace, oldest first."""
        listed = await self.call("run.list", namespace=namespace, agent=PASS_AGENT, **filters)
        rows = [r for r in listed["runs"] if is_pass_run_id(r["run_id"])]
        return sorted(rows, key=lambda r: r["run_id"])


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


def _plant(
    ch_client: Any, org: _Org, namespace: str, started: int, status: str, metadata: str
) -> str:
    """Write a pass row no op writes: one a dead worker left, or one a tick closed.
    Returns its id."""
    run_id = pass_run_id(started)
    ch_client.insert(
        "loom.agent_runs",
        [
            [
                org.org,
                namespace,
                PASS_AGENT,
                run_id,
                PASS_GOAL,
                status,
                datetime.fromtimestamp(started, UTC),
                metadata,
                PASS_VERSION_BASE,
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "run_id",
            "goal",
            "status",
            "started_at",
            "metadata",
            "version",
        ],
    )
    return run_id


async def _with_the_switch_on(
    org: _Org, namespace: str, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """`curator.status` of the namespace as a replica with the deployment's switch on
    answers it: the handler in-process, on the store the server under test writes to."""
    monkeypatch.setattr(settings, "curator_enabled", True)
    out = await curator_status.handle_curator_status(
        CuratorStatusInput(org=org.org, namespace=namespace, sections=["proposals"])
    )
    return out.model_dump()


def _setup_served(answer: dict[str, Any], switch: bool) -> dict[str, Any]:
    """`answer` of a replica with the switch on, as the server under test answers it:
    the entry of the deployment's switch follows that server's own."""
    setup = [
        {**entry, "met": switch} if entry["code"] == "deployment_on" else entry
        for entry in answer["setup"]
    ]
    return {**answer, "setup": setup}


def _served(state: str, switch: bool) -> str:
    """The state the server under test answers for a namespace a replica with the switch
    on answers `state` for."""
    return state if switch or state == "off" else "deployment_off"


def _at(epoch_s: int) -> str:
    """`epoch_s` as the run ledger serves a time."""
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _epoch(served: str) -> float:
    """The epoch second of a time the run ledger served."""
    return datetime.fromisoformat(served.removesuffix("Z")).replace(tzinfo=UTC).timestamp()


async def test_an_opted_in_namespace_gets_one_pass_per_cadence(org: _Org) -> None:
    """A second tick inside the cadence that wrote a second row would count the
    namespace every 300 s, and a pass `run.list` does not serve leaves a member no way
    to see that it ran."""
    team = await org.namespace("findings")
    began = int(time.time())
    first = await worker.run_pass()
    assert first["passes"] >= 1 and first["failed"] == 0, first

    (row,) = await org.passes(team)
    assert began <= int(row["run_id"].removeprefix("cur-")) <= int(time.time())
    assert (row["agent"], row["user_id"], row["session_id"]) == (PASS_AGENT, "-", "-")
    assert (row["environment"], row["goal"], row["status"]) == ("worker", PASS_GOAL, "completed")
    assert (row["memories_used"], row["memories_written"]) == ([], [])
    # A namespace with nothing to find: every section counted, each at zero.
    meta = row["metadata"]
    assert (meta["mode"], meta["outcome"], meta["unavailable"]) == ("findings", "ok", {})
    assert meta["counts"] == dict.fromkeys(codes.SECTIONS, 0)
    got = await org.call("run.get", namespace=team, run_id=row["run_id"])
    assert got["run"]["status"] == "completed"

    await worker.run_pass()
    assert [r["run_id"] for r in await org.passes(team)] == [row["run_id"]]
    # A pass used and wrote no memory: the fold that keeps runs with memory activity
    # leaves it out, and the one that keeps the rest serves it.
    assert await org.passes(team, memory_activity="with") == []
    assert [r["run_id"] for r in await org.passes(team, memory_activity="without")] == [
        row["run_id"]
    ]


async def test_a_namespace_set_to_off_gets_none(org: _Org) -> None:
    """The mode is the namespace's consent to be read: a pass on a namespace that
    turned it off, or never set it, reads what nobody allowed."""
    never, turned_off, on = (
        await org.namespace("off"),
        await org.namespace("findings"),
        await org.namespace("findings"),
    )
    await org.call(
        "namespace.register", namespace=turned_off, owner_email=OWNER, curator_mode="off"
    )
    await worker.run_pass()
    # The tick ran in this org: the namespace that is on has its pass.
    assert len(await org.passes(on)) == 1
    assert await org.passes(never) == [] and await org.passes(turned_off) == []


async def test_two_ticks_and_a_dead_pass_leave_one_pass(org: _Org, ch_client: Any) -> None:
    """A replica that died in a pass leaves its row active and its lease to lapse. Two
    replicas then tick at once: without the lease and the read under it both would run
    the pass, and without the abandon rule the dead row would block the namespace."""
    team = await org.namespace("findings")
    started = int(time.time()) - codes.PASS_ABANDONED_SECONDS - 1
    dead = _plant(ch_client, org, team, started, "active", '{"mode":"findings","outcome":""}')
    (planted,) = await org.passes(team)
    assert (planted["run_id"], planted["status"]) == (dead, "active")

    ticks = await asyncio.gather(worker.run_pass(), worker.run_pass())
    assert all(t["failed"] == 0 for t in ticks), ticks

    closed, *later = await org.passes(team)
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert [(r["status"], r["metadata"]["outcome"]) for r in later] == [("completed", "ok")]


async def test_status_follows_a_pass(org: _Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin who turned the curator on reads the state to learn whether it runs. A
    state that stays `off` after the mode is set, or `waiting` after a pass ran, or a
    last pass that is not the row `run.list` serves, tells them the wrong thing."""
    switch = await org.switch_on()
    team = await org.namespace("off")
    off = await org.status(team)
    assert (off["mode"], off["state"], off["next_due_at"], off["last_pass"]) == (
        "off",
        "off",
        None,
        None,
    )
    assert _setup_served(await _with_the_switch_on(org, team, monkeypatch), switch) == off

    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="findings")
    before = time.time()
    waiting = await _with_the_switch_on(org, team, monkeypatch)
    assert (waiting["mode"], waiting["state"], waiting["last_pass"]) == (
        "findings",
        "waiting",
        None,
    )
    # The first pass is due at the time of the call, which the ledger serves in seconds.
    assert int(before) <= _epoch(waiting["next_due_at"]) <= time.time()
    served = await org.status(team)
    assert (served["mode"], served["state"], served["last_pass"]) == (
        "findings",
        _served("waiting", switch),
        None,
    )
    assert (served["next_due_at"] is not None) == switch

    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    last = {
        "run_id": row["run_id"],
        "started_at": row["started_at"],
        "status": "completed",
        "outcome": "ok",
        "duration_ms": row["duration_ms"],
        "mode": "findings",
        "counts": dict.fromkeys(codes.SECTIONS, 0),
        **NO_MODEL_WORK,
    }
    due = _at(int(row["run_id"].removeprefix("cur-")) + int(settings.curator_cadence_seconds))
    ok = await _with_the_switch_on(org, team, monkeypatch)
    assert (ok["mode"], ok["state"], ok["next_due_at"], ok["last_pass"]) == (
        "findings",
        "ok",
        due,
        last,
    )
    served = await org.status(team)
    assert (served["mode"], served["state"], served["last_pass"]) == (
        "findings",
        _served("ok", switch),
        last,
    )
    assert served["next_due_at"] == (due if switch else None)

    # Off again: no pass is due, and the pass that ran is still the last one.
    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="off")
    served = await org.status(team)
    assert (served["mode"], served["state"], served["next_due_at"], served["last_pass"]) == (
        "off",
        "off",
        None,
        last,
    )


async def test_a_failed_pass_is_reported_with_its_outcome(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick that closes a dead pass and stops before the pass that follows leaves the
    namespace's newest pass `failed` and `abandoned`. Read as `ok`, a namespace whose
    passes keep dying looks like one that is counted every day."""
    switch = await org.switch_on()
    team = await org.namespace("findings")
    started = int(time.time()) - 300
    closed = _plant(
        ch_client,
        org,
        team,
        started,
        "failed",
        '{"mode":"findings","outcome":"abandoned","counts":{},"unavailable":{},"duration_ms":0}',
    )
    (row,) = await org.passes(team)
    assert (row["run_id"], row["status"]) == (closed, "failed")
    last = {
        "run_id": closed,
        "started_at": row["started_at"],
        "status": "failed",
        "outcome": "abandoned",
        "duration_ms": 0,
        "mode": "findings",
        "counts": {},
        **NO_MODEL_WORK,
    }
    failed = await _with_the_switch_on(org, team, monkeypatch)
    assert (failed["state"], failed["last_pass"]) == ("failed", last)
    assert failed["next_due_at"] == _at(started + int(settings.curator_cadence_seconds))
    served = await org.status(team)
    assert (served["state"], served["last_pass"]) == (_served("failed", switch), last)

    # The next tick runs the pass the close was to be followed by, and the state follows.
    assert (await worker.run_pass())["failed"] == 0
    after = await _with_the_switch_on(org, team, monkeypatch)
    assert after["state"] == "ok"
    assert (after["last_pass"]["status"], after["last_pass"]["outcome"]) == ("completed", "ok")
    assert after["last_pass"]["run_id"] > closed


GUIDE = "GUIDE-MARK This namespace holds how the team deploys."


class _Model:
    """A model in place of the deployment's: it answers every call with one object,
    charges `cost_usd` for it and keeps each prompt it was sent."""

    def __init__(self, answer: str, cost_usd: float = 0.0) -> None:
        self.answer = answer
        self.cost_usd = cost_usd
        self.prompts: list[str] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.prompts.append(user)
        if self.cost_usd:
            cost_accumulator.report_charge("scripted-1", self.cost_usd)
        return SimpleNamespace(text=self.answer)


def _asks(monkeypatch: pytest.MonkeyPatch, model: _Model) -> None:
    """The tick asks `model`, as a deployment with a provider asks its own."""
    monkeypatch.setattr(curator_gates, "no_model_error", lambda: "")
    monkeypatch.setattr(curator_opinions.llm_client, "get_llm_client", lambda: model)


async def _propose(org: _Org, namespace: str, key: str, value: Any, **more: Any) -> dict[str, Any]:
    filed = await org.call(
        "memory.set",
        namespace=namespace,
        agent="bot",
        memory_key=key,
        value=value,
        proposed=True,
        **more,
    )
    assert filed["status"] == "proposed", filed
    return filed


async def _advice(org: _Org, namespace: str) -> dict[str, Any]:
    """What `memory.proposals` advises for each pending proposal, by key."""
    listed = await org.call("memory.proposals", namespace=namespace)
    return {p["memory_key"]: (p["advice"], p["advice_reasons"]) for p in listed["proposals"]}


async def test_an_assist_pass_stores_opinions_and_status_serves_the_current_ones(
    org: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an opinion on a since-edited proposal is served, when a proposal a
    model may not be sent reaches a prompt, when the pass row holds a value, or when
    `advice` changes with an opinion."""
    model = _Model('{"verdict": "does_not_fit", "reason": "not_durable"}')
    _asks(monkeypatch, model)
    team = await org.namespace("assist")
    await org.call("namespace.guide_set", namespace=team, content=GUIDE, expected_revision=0)
    kept = await _propose(org, team, "deploy-window", "KEPT-MARK Deploys wait for a second review.")
    await _propose(org, team, "lunch-order", "EDITED-MARK The team orders lunch at noon.")
    await _propose(org, team, "rollback-rule", {"rule": "OBJECT-MARK roll back first"})
    # Two a model may not be sent: a `high` row, and a row of one user's scope.
    await _propose(org, team, "payroll-note", "SECRET-MARK payroll.", sensitivity="high")
    await _propose(org, team, "own-note", "PRIVATE-MARK a note.", user_id="alice")
    # And one whose label lets it through: its writer called a credential `low`.
    labelled = await _propose(
        org, team, "db-login", "LOW-MARK the deploy password=hunter2xyzzy42", sensitivity="low"
    )
    advice = await _advice(org, team)

    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    meta = row["metadata"]
    assert (row["status"], meta["mode"], meta["outcome"]) == ("completed", "assist", "ok")
    assert (meta["model"], meta["llm_calls"], meta["spend_usd"]) == ("ok", 3, 0.0)
    assert meta["prompt_version"] == 1
    sent = "\n".join(model.prompts)
    assert all(mark in sent for mark in ("GUIDE-MARK", "KEPT-MARK", "EDITED-MARK", "OBJECT-MARK"))
    assert "SECRET-MARK" not in sent and "PRIVATE-MARK" not in sent
    # The text is read, whatever the row is marked: the row says the proposal got no opinion.
    assert "LOW-MARK" not in sent and "hunter2" not in sent
    (passed_over,) = meta["unanswered"]
    assert set(passed_over) == {"memory_id", "hash_prefix", "guide_revision"}
    assert (passed_over["memory_id"], passed_over["guide_revision"]) == (labelled["memory_id"], 1)
    # The row holds ids and codes: no value, and no word of the model's.
    assert all(
        set(o) == {"memory_id", "hash_prefix", "verdict", "reason", "guide_revision"}
        and (o["verdict"], o["reason"], o["guide_revision"]) == ("does_not_fit", "not_durable", 1)
        for o in meta["opinions"]
    ), meta["opinions"]
    assert "MARK" not in str(meta) and "hunter2" not in str(meta)

    served = await org.call("curator.status", namespace=team, sections=["proposals", "opinions"])
    # The newest proposal first.
    assert [o["memory_key"] for o in served["opinions"]["items"]] == [
        "rollback-rule",
        "lunch-order",
        "deploy-window",
    ]
    assert served["opinions"]["items"][2] == {
        "memory_id": kept["memory_id"],
        "memory_key": "deploy-window",
        "verdict": {"code": "does_not_fit", "title": "Does not fit the guide"},
        "reason": {
            "code": "not_durable",
            "title": "True for a moment, a task or one person only",
        },
        "guide_revision": 1,
        "prompt_version": 1,
    }
    assert served["opinions"]["withheld"] == []
    assert _opinion_counts(served) == (3, 0)
    last = served["last_pass"]
    assert (last["mode"], last["model"], last["llm_calls"], last["spend_usd"]) == (
        "assist",
        "ok",
        3,
        0.0,
    )
    named = await org.call(
        "curator.status", namespace=team, sections=["opinions"], memory_ids=[kept["memory_id"]]
    )
    assert [o["memory_key"] for o in named["opinions"]["items"]] == ["deploy-window"]

    # An opinion changes no advice: the listing reads as it did before the pass.
    assert await _advice(org, team) == advice
    # The proposal is edited: the model read other content, so its opinion is not served.
    await _propose(org, team, "lunch-order", "The team orders lunch at one.")
    after = await org.call("curator.status", namespace=team, sections=["proposals", "opinions"])
    assert [o["memory_key"] for o in after["opinions"]["items"]] == [
        "rollback-rule",
        "deploy-window",
    ]
    assert _withheld(after) == {"lunch-order": "proposal_changed"}
    assert _opinion_counts(after) == (2, 1)
    # A newer guide: no verdict answers it, so none is served.
    await org.call(
        "namespace.guide_set", namespace=team, content=GUIDE + " Two.", expected_revision=1
    )
    newer = await org.call("curator.status", namespace=team, sections=["opinions"])
    assert newer["opinions"]["items"] == []
    assert _withheld(newer) == {
        "rollback-rule": "evidence_changed",
        "lunch-order": "proposal_changed",
        "deploy-window": "evidence_changed",
    }
    # `findings` again: the namespace no longer asks a model, and no opinion is served.
    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="findings")
    off = await org.call("curator.status", namespace=team, sections=["proposals", "opinions"])
    assert off["opinions"] == NO_OPINIONS
    assert _opinion_counts(off) == (0, 0)


def _withheld(answer: dict[str, Any]) -> dict[str, str]:
    """Why each withheld opinion of a `curator.status` answer is withheld, by key, in
    the order listed."""
    return {w["memory_key"]: w["reason"] for w in answer["opinions"]["withheld"]}


def _opinion_counts(answer: dict[str, Any]) -> tuple[int, int]:
    """The served verdicts and the withheld opinions the queue's section counts."""
    return answer["proposals"]["with_opinion"], answer["proposals"]["opinion_withheld"]


async def test_editing_a_proposal_withholds_its_opinion_with_the_reason(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal whose opinion stopped applying reads as one no model was
    asked about, when a verdict given under an earlier revision of the guide is served,
    or when an entry outlives the pass that asked again."""
    _asks(monkeypatch, _Model('{"verdict": "fits", "reason": "in_scope"}'))
    team = await org.namespace("assist")
    await org.call("namespace.guide_set", namespace=team, content=GUIDE, expected_revision=0)
    await _propose(org, team, "deploy-window", "Deploys wait for a second review.")
    await _propose(org, team, "rollback-rule", "Roll back before you debug.")
    # The proposal edited below is filed last, so it is the newest and the last written:
    # the lists have one order whichever second each proposal was filed in.
    edited = await _propose(org, team, "lunch-order", "The team orders lunch at noon.")
    assert (await worker.run_pass())["failed"] == 0
    sections = ["proposals", "opinions"]
    served = await org.call("curator.status", namespace=team, sections=sections)
    assert (_opinion_counts(served), served["opinions"]["withheld"]) == ((3, 0), [])

    # Proposed again with other text: the model read text the proposal no longer holds.
    await _propose(org, team, "lunch-order", "The team orders lunch at one.")
    after = await org.call("curator.status", namespace=team, sections=sections)
    assert [o["memory_key"] for o in after["opinions"]["items"]] == [
        "rollback-rule",
        "deploy-window",
    ]
    assert after["opinions"]["withheld"] == [
        {
            "memory_id": edited["memory_id"],
            "memory_key": "lunch-order",
            "reason": "proposal_changed",
            "title": "Text changed since opinion",
        }
    ]
    assert _opinion_counts(after) == (2, 1)

    # A new revision of the guide: the others answer a guide the namespace no longer has.
    await org.call(
        "namespace.guide_set", namespace=team, content=GUIDE + " Two.", expected_revision=1
    )
    newer = await org.call("curator.status", namespace=team, sections=sections)
    assert newer["opinions"]["items"] == []
    assert _withheld(newer) == {
        "rollback-rule": "evidence_changed",
        "lunch-order": "proposal_changed",
        "deploy-window": "evidence_changed",
    }
    assert {w["title"] for w in newer["opinions"]["withheld"]} == {
        "Text changed since opinion",
        "Guide changed since opinion",
    }
    assert _opinion_counts(newer) == (0, 3)
    # `limit` and `memory_ids` bound the entries as they bound the verdicts.
    cut = await org.call("curator.status", namespace=team, sections=sections, limit=1)
    assert (list(_withheld(cut)), _opinion_counts(cut)) == (["lunch-order"], (0, 3))
    named = await org.call(
        "curator.status", namespace=team, sections=sections, memory_ids=[edited["memory_id"]]
    )
    assert list(_withheld(named)) == ["lunch-order"]

    # The next pass asks about each again, and every verdict is served. Only this
    # namespace is made due: its newest pass reads as closed abandoned, which a tick
    # follows with a pass whatever its age. A clock moved a cadence ahead would make
    # every namespace of the store due.
    last = (await org.passes(team))[-1]["run_id"]
    _plant(
        ch_client,
        org,
        team,
        pass_started_s(last) + 1,
        "failed",
        '{"mode":"assist","outcome":"abandoned","counts":{},"unavailable":{},"duration_ms":0}',
    )
    assert (await worker.run_pass())["failed"] == 0
    # The pass row of this namespace: a count of prompts would hold every namespace's.
    newest = (await org.passes(team))[-1]["metadata"]
    assert (newest["llm_calls"], {o["guide_revision"] for o in newest["opinions"]}) == (3, {2})
    again = await org.call("curator.status", namespace=team, sections=sections)
    assert [(o["memory_key"], o["guide_revision"]) for o in again["opinions"]["items"]] == [
        ("lunch-order", 2),
        ("rollback-rule", 2),
        ("deploy-window", 2),
    ]
    assert (again["opinions"]["withheld"], _opinion_counts(again)) == ([], (3, 0))


async def test_a_deleted_or_erased_proposal_serves_no_withheld_entry(
    org: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry names a proposal that is no longer pending: a rejected, a
    deleted or an erased one would be listed, and counted, as waiting for an opinion."""
    _asks(monkeypatch, _Model('{"verdict": "fits", "reason": "in_scope"}'))
    team, erased = await org.namespace("assist"), await org.namespace("assist")
    for namespace in (team, erased):
        await org.call(
            "namespace.guide_set", namespace=namespace, content=GUIDE, expected_revision=0
        )
    for key in ("kept-rule", "rejected-rule", "deleted-rule"):
        await _propose(org, team, key, f"The {key} holds for every deploy.")
    await _propose(org, erased, "erased-rule", "The erased rule holds for every deploy.")
    assert (await worker.run_pass())["failed"] == 0
    # A new revision of each guide: every stored opinion is withheld.
    for namespace in (team, erased):
        await org.call(
            "namespace.guide_set",
            namespace=namespace,
            content=GUIDE + " Two.",
            expected_revision=1,
        )
    sections = ["proposals", "opinions"]
    before = await org.call("curator.status", namespace=team, sections=sections)
    assert set(_withheld(before)) == {"kept-rule", "rejected-rule", "deleted-rule"}
    assert _opinion_counts(before) == (0, 3)
    there = await org.call("curator.status", namespace=erased, sections=sections)
    assert (list(_withheld(there)), _opinion_counts(there)) == (["erased-rule"], (0, 1))

    listed = await org.call("memory.proposals", namespace=team)
    hashes = {p["memory_key"]: p["content_sha256"] for p in listed["proposals"]}
    rejected = await org.call(
        "memory.proposal_decide",
        namespace=team,
        memory_keys=["rejected-rule"],
        decision="reject",
        approved_sha256={"rejected-rule": hashes["rejected-rule"]},
    )
    assert [d["decided"] for d in rejected["results"]] == [True], rejected
    await org.call("memory.delete", namespace=team, agent="bot", memory_key="deleted-rule")
    erasure = await org.call(
        "erasure.request", scope_type="namespace", scope_value=erased, requester="sa:ops"
    )
    assert erasure["status"] == "completed", erasure

    after = await org.call("curator.status", namespace=team, sections=sections)
    assert (_withheld(after), _opinion_counts(after)) == (
        {"kept-rule": "evidence_changed"},
        (0, 1),
    )
    gone = await org.call("curator.status", namespace=erased, sections=sections)
    assert (gone["opinions"], _opinion_counts(gone)) == (NO_OPINIONS, (0, 0))


async def test_spend_is_recorded_for_the_namespace_under_the_curator_operation(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call's cost is missing from the namespace's spend or recorded under
    another operation, or when the calls go on more than one call past the curator's
    share of the namespace's daily cost cap."""
    cap, per_call, filed = 0.40, 0.04, 6
    share = float(settings.curator_cap_share)
    model = _Model('{"verdict": "fits", "reason": "in_scope"}', cost_usd=per_call)
    _asks(monkeypatch, model)
    team = f"team-{uuid.uuid4().hex[:8]}"
    await org.call(
        "namespace.register",
        namespace=team,
        owner_email=OWNER,
        curator_mode="assist",
        daily_cost_cap_usd=cap,
    )
    await org.call("namespace.guide_set", namespace=team, content=GUIDE, expected_revision=0)
    for i in range(filed):
        await _propose(org, team, f"rule-{i}", f"Rule {i} of the deploy checklist.")

    await get_emitter().start()
    try:
        assert (await worker.run_pass())["failed"] == 0
    finally:
        await get_emitter().flush_now()
    (row,) = await org.passes(team)
    meta = row["metadata"]
    # The share ends the model work and leaves the pass completed.
    assert (row["status"], meta["outcome"], meta["model"]) == ("completed", "ok", "over_cap")
    calls = meta["llm_calls"]
    assert calls == len(model.prompts) == len(meta["opinions"]) < filed
    # The calls stop at the first read that finds the share spent: at most one call past it.
    assert share * cap <= calls * per_call < share * cap + per_call + 1e-9
    assert meta["spend_usd"] == pytest.approx(calls * per_call)

    spent = ch_client.query(
        "SELECT operation, agent, user_id, session_id, toFloat64(sum(upstream_cost_usd)) AS usd, "
        "sum(llm_calls) AS calls FROM loom.agent_events WHERE org = {org:String} "
        "AND namespace = {ns:String} AND upstream_cost_usd > 0 "
        "GROUP BY operation, agent, user_id, session_id",
        parameters={"org": org.org, "ns": team},
    ).result_rows
    assert [r[:4] for r in spent] == [("worker.curator", PASS_AGENT, "-", "-")], spent
    assert (spent[0][4], spent[0][5]) == (pytest.approx(calls * per_call), calls)

    # `curator.status` shows that spend against the curator's share of the cap, and
    # lists the share as what the opinions wait for.
    served = await org.call("curator.status", namespace=team, sections=["budget"])
    assert served["budget"] == {
        "cap_usd": cap,
        "spent_24h_usd": pytest.approx(calls * per_call),
        "curator_cap_usd": pytest.approx(share * cap),
        "curator_spent_24h_usd": pytest.approx(calls * per_call),
        "unavailable": "",
    }
    met = {entry["code"]: entry["met"] for entry in served["setup"]}
    assert (met["under_cap"], met["guide"], met["mode"]) == (False, True, True)


async def test_setup_says_why_no_opinion_was_given(
    org: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `guide` reads met for a namespace without one, or when the pass of
    such a namespace says anything but that no model was called."""
    model = _Model('{"verdict": "fits", "reason": "in_scope"}')
    _asks(monkeypatch, model)
    team = await org.namespace("assist")
    await _propose(org, team, "deploy-window", "Deploys wait for a second review.")

    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    meta = row["metadata"]
    assert (row["status"], meta["mode"], meta["outcome"]) == ("completed", "assist", "ok")
    assert (meta["model"], meta["llm_calls"], meta["opinions"]) == ("not_called", 0, [])
    assert model.prompts == []

    served = await org.call("curator.status", namespace=team, sections=["opinions", "budget"])
    assert served["last_pass"]["model"] == "not_called"
    assert served["opinions"] == NO_OPINIONS
    # Every prerequisite is listed, with who can change it; the guide is the one the
    # namespace's admin has left.
    assert [entry["code"] for entry in served["setup"]] == [p.code for p in codes.SETUP]
    setup = {entry["code"]: entry for entry in served["setup"]}
    assert setup["guide"] == {
        "code": "guide",
        "title": "The namespace has a guide",
        "needed_for": "opinions",
        "met": False,
        "changed_by": "namespace_admin",
    }
    assert (setup["mode"]["met"], setup["model_on"]["met"], setup["under_cap"]["met"]) == (
        True,
        True,
        True,
    )
    # The deployment's switch is the server's own: the entry and the state agree on it.
    assert setup["deployment_on"]["met"] is await org.switch_on()
    assert (served["state"] == "deployment_off") is not setup["deployment_on"]["met"]
    # Nothing was spent, and the curator's cap is its share of the namespace's.
    budget = served["budget"]
    assert (budget["unavailable"], budget["curator_spent_24h_usd"]) == ("", 0.0)
    assert budget["curator_cap_usd"] == pytest.approx(
        float(settings.curator_cap_share) * budget["cap_usd"]
    )

    # With a guide the entry is met, in every section the call asks for.
    await org.call("namespace.guide_set", namespace=team, content=GUIDE, expected_revision=0)
    after = await org.call("curator.status", namespace=team, sections=["proposals"])
    assert {entry["code"]: entry["met"] for entry in after["setup"]}["guide"] is True
    assert after["budget"] is None


QUESTION = "what is the refund window for annual plans"
ANSWERS = (
    "What is the refund window for annual plans? The refund window for annual plans is "
    "thirty days from the day of purchase."
)
OTHER = "The office kitchen is cleaned on Fridays and the dishwasher runs overnight."


async def _asked(org: _Org, namespace: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Three people asked `QUESTION` in the namespace and found nothing, on a
    deployment that records knowledge gaps and keeps query text, and the gap build
    grouped them. Returns the gap's id."""
    from server.core.ch import get_client

    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "query")
    monkeypatch.setattr(gaps_app, "every_replica_erases_gaps", lambda: True)
    head = normalize_query(QUESTION)
    await get_client().insert(
        "loom.search_misses",
        [
            {"org": org.org, "namespace": namespace, "asker": user, "normalized": head}
            for user in ("u1", "u2", "u3")
        ],
    )
    assert await knowledge_gaps.build_namespace(org.org, namespace) == 1
    return gap_id(org.org, namespace, head)


async def _document(
    org: _Org, namespace: str, uri: str, content: str, mint_test_token: Any = None, user: str = ""
) -> None:
    """Add a document to the namespace: one written for no one user, or with `user`
    one written for that user."""
    token = (
        mint_test_token(org=org.org, namespaces=["*"], roles=["writer"], read_user_id=user)
        if user
        else org.token
    )
    r = await org.client.post(
        "/v1/knowledge.add",
        json={"org": org.org, "namespace": namespace, "source_uri": uri, "content": content},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200 and r.json()["chunks_created"] >= 1, r.text[:400]


async def _walked(org: _Org, namespace: str, gap: str) -> dict[str, Any]:
    """Run one tick and return the questions its pass row holds for the namespace:
    the one question, by the keyed hash the row names it with."""
    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(namespace)
    questions = row["metadata"]["questions"]
    assert list(questions["by_hash"]) == [curator_questions.question_hash(gap)]
    # The row holds counts, hashes and codes: no question, no gap id and no draft key.
    stored = str(row["metadata"])
    assert "refund" not in stored and gap not in stored
    assert curator_questions.draft_key(gap) not in stored
    return questions


def _written(ch_client: Any, org: _Org, namespace: str) -> tuple[int, int]:
    """How many memory rows the namespace holds, in any status, and how many
    candidates wait in its review queue."""
    scope = {"org": org.org, "ns": namespace}
    where = "WHERE org = {org:String} AND namespace = {ns:String}"
    memory = ch_client.query(f"SELECT count() FROM loom.memory {where}", parameters=scope)
    queued = ch_client.query(f"SELECT count() FROM loom.learnings_queue {where}", parameters=scope)
    return int(memory.result_rows[0][0]), int(queued.result_rows[0][0])


async def test_a_repeated_question_with_a_shared_document_is_draftable(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a question a shared document answers is not counted as `draftable`,
    when the count is not 1, or when the pass writes a fact for it."""
    # On a deployment without a model provider the pass drafts no answer, so the
    # question keeps the walk's code (the draft step: tests/integration/test_curator.py).
    monkeypatch.setattr(curator_gates, "no_model_error", lambda: "no provider is set")
    team = await org.namespace("assist")
    await _document(org, team, "kb://refunds.md", ANSWERS)
    gap = await _asked(org, team, monkeypatch)

    questions = await _walked(org, team, gap)
    assert questions["counts"] == {"draftable": 1}
    assert list(questions["by_hash"].values()) == ["draftable"]
    assert _written(ch_client, org, team) == (0, 0)
    stored = await curator_questions.memory_repo.get_by_key(
        curator_questions.memory_repo.Identity(org=org.org, namespace=team, agent=PASS_AGENT),
        curator_questions.draft_key(gap),
        scope=curator_questions.WHOLE_NAMESPACE,
        strong=True,
        include_tombstoned=True,
    )
    assert stored is None
    # `curator.status` serves the count with the code's title, and every prerequisite
    # of a draftable question as met.
    served = await org.call("curator.status", namespace=team, sections=["proposals"])
    assert served["last_pass"]["questions"] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 1}
    ]
    setup = {entry["code"]: entry for entry in served["setup"]}
    assert setup["shared_documents"] == {
        "code": "shared_documents",
        "title": "The namespace holds a document written for no one user",
        "needed_for": "drafts",
        "met": True,
        "changed_by": "namespace_admin",
    }
    assert setup["no_mirrored_source"]["met"] is True


async def test_a_question_answered_only_by_a_users_own_document_has_no_evidence(
    org: _Org, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a passage of a document written for one user counts as one of a
    shared document: the namespace's shared document says nothing on the question."""
    team = await org.namespace("assist")
    await _document(org, team, "kb://kitchen.md", OTHER)
    await _document(org, team, "kb://my-notes.md", ANSWERS, mint_test_token, user="alice")
    gap = await _asked(org, team, monkeypatch)

    questions = await _walked(org, team, gap)
    assert questions["counts"] == {"draftable": 0, "no_evidence": 1}
    served = await org.call("curator.status", namespace=team, sections=["proposals"])
    assert served["last_pass"]["questions"] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 0},
        {"code": "no_evidence", "title": "No shared document answers it", "count": 1},
    ]


async def test_a_question_with_a_definition_draft_is_left_to_it(
    org: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a question whose gap a definition draft claims is counted as
    `draftable`: two drafts would then answer one question."""
    from server.knowledge.api.models_gaps import KnowledgeGapsDraftInput
    from server.knowledge.app.gap_drafts import handle_gap_draft
    from server.llm import client
    from server.llm.fake import FakeLLMClient

    monkeypatch.setattr(client, "get_llm_client", FakeLLMClient)
    team = await org.namespace("assist")
    await _document(org, team, "kb://refunds.md", ANSWERS)
    gap = await _asked(org, team, monkeypatch)
    await handle_gap_draft(KnowledgeGapsDraftInput(org=org.org, namespace=team, gap_id=gap))
    assert await definition_drafts.already_claimed(org.org, team, "knowledge_gap", gap)

    questions = await _walked(org, team, gap)
    assert questions["counts"] == {"draftable": 0, "definition_draft_exists": 1}


async def test_a_question_whose_accepted_draft_left_only_its_fact_is_already_drafted(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk reads the gap's draft key under another identity than the
    one a promotion writes its fact under: with no candidate row, the fact is the one
    record of the accepted draft, and the question would be drafted a second time."""
    team = await org.namespace("assist")
    await _document(org, team, "kb://refunds.md", ANSWERS)
    gap = await _asked(org, team, monkeypatch)
    # The write a promotion sends for a draft of the gap, and no candidate row.
    draft = {
        "candidate_id": str(uuid.uuid4()),
        "memory_key": curator_questions.draft_key(gap),
        "proposed_value": json.dumps("Annual plans are refunded within thirty days."),
        "evidence": json.dumps({"kind": "document", "key": "kb://refunds.md"}),
    }
    write = curator_draft_review.fact(org.org, team, draft)
    assert (write.agent, write.user_id, write.session_id) == (PASS_AGENT, "-", "-")
    await org.call("memory.set", **write.model_dump(exclude_unset=True, exclude={"org"}))
    assert _written(ch_client, org, team) == (1, 0)

    questions = await _walked(org, team, gap)
    assert questions["counts"] == {"draftable": 0, "already_drafted": 1}


def _finding_counts_rows(ch_client: Any, org: _Org, namespace: str) -> int:
    """The rows `loom.namespace_finding_counts` holds of the namespace."""
    found = ch_client.query(
        "SELECT count() FROM loom.namespace_finding_counts"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": namespace},
    )
    return int(found.result_rows[0][0])


async def test_an_erasure_opened_during_the_pass_stores_no_counts(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass an erasure reached keeps the finding counts it took: the
    reports ran before the erasure was read and may count what it deleted since, and
    the table's rows outlive the namespace."""
    from server.core.ch import get_client

    erased, kept = await org.namespace("findings"), await org.namespace("findings")
    count_sections = curator_status.count_sections
    opened: list[str] = []

    async def opening(o: str, namespace: str, sections: Any, limit: int) -> Any:
        # The erasure opens once the pass is under way, before its reports run.
        if (o, namespace) == (org.org, erased) and not opened:
            opened.append(namespace)
            erasure = {
                "id": uuid.uuid4(),
                "org": org.org,
                "scope_type": "namespace",
                "scope_value": erased,
                "requester": "test",
                "status": "in_progress",
                "failure_reason": "",
                "version": time.time_ns(),
            }
            await get_client().insert("loom.erasure_requests", [erasure])
        return await count_sections(o, namespace, sections, limit)

    monkeypatch.setattr(curator_status, "count_sections", opening)
    try:
        assert (await worker.run_pass())["failed"] == 0
        (row,) = await org.passes(erased)
    finally:
        # A recovery worker would otherwise run this saga.
        await get_client().execute(
            "DELETE FROM loom.erasure_requests WHERE org = {org:String}", {"org": org.org}
        )
    assert opened == [erased]
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "erasure")
    assert (row["metadata"]["counts"], row["metadata"]["findings_stored"]) == ({}, False)
    assert _finding_counts_rows(ch_client, org, erased) == 0
    # The counts were there to store: the other namespace's pass of the tick kept its own.
    (other,) = await org.passes(kept)
    assert (other["metadata"]["outcome"], other["metadata"]["findings_stored"]) == ("ok", True)
    assert _finding_counts_rows(ch_client, org, kept) == 1


async def test_a_restricted_namespace_that_is_not_served_stores_no_counts(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reports of a pass read a restricted namespace on a deployment
    that does not serve restricted namespaces to its workers: the counts would be a
    read of it that no audit row records."""
    secret, plain = await org.namespace("findings"), await org.namespace("findings")
    # An operator's change to the directory row, written as a later version of it: no
    # op of this test's token classifies a namespace.
    ch_client.command(
        "INSERT INTO loom.namespaces SELECT * REPLACE ('restricted' AS classification,"
        " updated_at + 1 AS updated_at) FROM loom.namespaces FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": secret},
    )

    def pass_rows(namespace: str) -> int:
        found = ch_client.query(
            "SELECT uniqExact(run_id) FROM loom.agent_runs WHERE org = {org:String}"
            " AND namespace = {ns:String} AND agent = {agent:String}",
            parameters={"org": org.org, "ns": namespace, "agent": PASS_AGENT},
        )
        return int(found.result_rows[0][0])

    monkeypatch.setattr(settings, "restricted_serve", False)
    assert (await worker.run_pass())["failed"] == 0
    assert (pass_rows(secret), _finding_counts_rows(ch_client, org, secret)) == (0, 0)
    # The tick ran in this org: the namespace beside it has its pass and its counts.
    assert (pass_rows(plain), _finding_counts_rows(ch_client, org, plain)) == (1, 1)

    # Served, the namespace is read by a pass like any other, after its access row.
    monkeypatch.setattr(settings, "restricted_serve", True)
    assert (await worker.run_pass())["failed"] == 0
    assert (pass_rows(secret), _finding_counts_rows(ch_client, org, secret)) == (1, 1)
