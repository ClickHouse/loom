"""A decision record's people fields on the real schema (docs/features/tasks-and-decisions.md,
"Who decided, who owns it"): the server sets each field's basis, never the client.

- An agent's owner is `asserted` with no evidence, `stated` when a stored turn it names
  states it, and `asserted` when the model's words are in no turn; a person's own sign-in
  session stores `reviewed` with no model call.
- A body's `decision_maker_basis`, `owner_basis` and `due_basis` are served with the three
  named in `ignored_args` and no `did_you_mean`, over HTTP, MCP's `loom_op` and the Python
  SDK's raw call, and the stored bases are the server's.
- A decision maker left out, equal to the calling agent, or one the server proved (an
  answer to a question with sign-in off) is `self`; a record stored before the people
  marks whose maker is its agent reads `self`.
- `decision.outcome` and a `decision.review` correction keep every people key of the
  record they revise.

Handlers, the evidence check and the operations over HTTP and MCP run in this process,
with the evidence model scripted; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import pytest

from server.core import pg
from server.memory.api.models_decision import DecisionRecordInput, DecisionRecordOutput
from server.memory.domain.decision_provenance import DecisionProvenance
from tests.integration import _decision_people as people
from tests.integration import _in_process
from tests.integration._decision_people import AGENT, DECISION, NS, OWNER_TURN
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

BASES = ("decision_maker_basis", "owner_basis", "due_basis")
# Every people key a record stores, as `decision_people.to_record` names them.
PEOPLE_KEYS = (
    "decision_maker",
    "decision_maker_ref",
    "decision_maker_basis",
    "owner",
    "owner_ref",
    "owner_basis",
    "due",
    "due_basis",
)


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A fresh org on this process's client, with every live replica past the people marks."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    if pg.enabled():
        pytest.skip("the cases read the stored records from ClickHouse")
    async with _in_process.stores():
        people.marks(monkeypatch)
        yield unique_org("decision-people")


async def _record(
    org: str, *, provenance: DecisionProvenance | None = None, **fields: Any
) -> tuple[DecisionRecordOutput, dict[str, Any]]:
    """A decision recorded in-process under a scenario of its own; its answer and its record
    as stored."""
    from server.memory.app.decision import handle_decision_record

    inp = DecisionRecordInput(
        org=org, namespace=NS, scenario=people.scenario(), **{**DECISION, **fields}
    )
    out = await handle_decision_record(inp, provenance=provenance)
    return out, await people.stored(org, out.memory_key)


async def test_an_agents_owner_is_asserted_or_stated_as_its_evidence_finds_it(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an owner sent with no evidence is stored as anything but asserted, when a
    stored turn that states it does not store it stated, or when words the model quotes that
    no turn holds store it stated."""
    uri = await people.meeting(org)
    model = people.evidence_model(
        monkeypatch,
        people.quotes(owner="Ana Ruiz will own the export rollout", due="done by April 2"),
        people.quotes(owner="Ana Ruiz owns every rollout we run"),
    )
    evidence = [{"source_uri": uri, "turn": 1}]

    out, rec = await _record(org, owner="Ana Ruiz")
    assert (rec["owner"], rec["owner_basis"]) == ("Ana Ruiz", "asserted")
    assert json.loads(rec["owner_ref"]) == {"group": "", "keys": [], "name": "Ana Ruiz"}
    assert (rec["decision_maker"], rec["decision_maker_basis"]) == (AGENT, "self")
    assert rec.get("due") is None and model.prompts == []

    out, rec = await _record(org, owner="Ana Ruiz", due=date(2031, 4, 2), evidence=evidence)
    assert (rec["owner_basis"], rec["due"], rec["due_basis"]) == ("stated", "2031-04-02", "stated")
    assert out.people.model_dump(mode="json") == {
        "decision_maker": AGENT,
        "decision_maker_basis": "self",
        "owner": "Ana Ruiz",
        "owner_basis": "stated",
        "due": "2031-04-02",
        "due_basis": "stated",
        "unlinked": ["owner"],
    }
    (prompt,) = model.prompts
    assert OWNER_TURN[1] in prompt

    out, rec = await _record(org, owner="Ana Ruiz", evidence=evidence)
    assert rec["owner_basis"] == "asserted" and out.people.owner_basis == "asserted"
    assert len(model.prompts) == 2


async def test_a_persons_own_session_stores_reviewed_with_no_model_call(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person signed in to their own session has a field they send stored as
    anything but reviewed, or the evidence they send checked by the model."""
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.auth.jwt import mint_token, verify_token
    from server.settings import settings

    uri = await people.meeting(org)
    model = people.evidence_model(monkeypatch)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    token = mint_token(
        subject="ana@example.com",
        org=org,
        namespaces=[NS],
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=False,
        session_id="s-ana",
        first_party=True,
    )
    await revocation.refresh()  # what every process loads before it verifies a token
    set_current_auth(verify_token(token))
    try:
        out, rec = await _record(
            org,
            owner="Ben Ode",
            decision_maker="Ana Ruiz",
            evidence=[{"source_uri": uri, "turn": 1}],
        )
    finally:
        set_current_auth(None)
    assert (rec["owner_basis"], rec["decision_maker_basis"]) == ("reviewed", "reviewed")
    assert (out.people.owner_basis, out.people.decision_maker_basis) == ("reviewed", "reviewed")
    assert model.prompts == []


async def test_a_sent_basis_is_served_named_and_never_stored(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a body's basis key is refused as a misspelled field, guessed at one in
    `did_you_mean`, left out of `ignored_args`, or stored, over HTTP, MCP's `loom_op` or the
    Python SDK's raw call."""
    sent = dict.fromkeys(BASES, "stated")
    async with people.served(monkeypatch) as client:
        for over in (people.over_http, people.over_mcp, people.over_sdk):
            body = {**DECISION, "org": org, "namespace": NS, "scenario": people.scenario()}
            out = await over(client, "decision.record", {**body, "owner": "Ana Ruiz", **sent})
            assert set(BASES) <= set(out["ignored_args"]), (over.__name__, out)
            assert "did_you_mean" not in out, (over.__name__, out)
            assert out["people"]["owner_basis"] == "asserted", over.__name__
            rec = await people.stored(org, out["memory_key"])
            assert (rec["owner_basis"], rec["decision_maker_basis"]) == ("asserted", "self")


async def test_a_decision_maker_who_is_the_writer_reads_self(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision maker the call leaves out, names as the calling agent, or that
    the server proved for an answer to a question with sign-in off, is stored as anything
    but self, or a record stored before the people marks whose maker is its agent reads
    anything but self."""
    from server.memory.app.decision import seed_decision

    for maker in ("", AGENT):
        _, rec = await _record(org, decision_maker=maker)
        assert (rec["decision_maker"], rec["decision_maker_basis"]) == (AGENT, "self")
    answered = f"process:{AGENT}"
    _, rec = await _record(
        org,
        decision_maker=answered,
        provenance=DecisionProvenance("cli", question_id="q-1", decision_maker=answered),
    )
    assert (rec["decision_maker"], rec["decision_maker_basis"]) == (answered, "self")

    people.marks(monkeypatch, on=False)
    out, rec = await _record(org)
    assert rec["decision_maker"] == AGENT and rec.get("decision_maker_basis") is None
    seed = await seed_decision(org, NS, out.memory_key)
    assert seed is not None
    assert (seed.decision_maker, seed.decision_maker_basis) == (AGENT, "self")


async def test_an_outcome_keeps_every_people_key(org: str) -> None:
    """Fails when `decision.outcome`, which writes the record again from the one it revises,
    drops or changes a people key."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome

    out, before = await _record(
        org, owner="Ana Ruiz", due=date(2031, 4, 2), decision_maker="Ben Ode"
    )
    await handle_decision_outcome(
        DecisionOutcomeInput(
            org=org, namespace=NS, memory_key=out.memory_key, realized_outcome="Shipped on time"
        )
    )
    after = await people.stored(org, out.memory_key)
    assert after["realized_outcome"] == "Shipped on time"
    assert {k: after.get(k) for k in PEOPLE_KEYS} == {k: before.get(k) for k in PEOPLE_KEYS}
    assert before["owner_basis"] == "asserted" and before["decision_maker_basis"] == "asserted"


async def test_a_correction_keeps_every_people_key(org: str) -> None:
    """Fails when a person's `decision.review` correction, which writes the record again
    from the current one with the fields they changed, drops a people key or changes one but
    the bases: a field no person confirmed turns `reviewed`."""
    from server.core.hashing import served_content_sha256
    from server.memory.api.models_decision import CorrectFields, DecisionReviewInput
    from server.memory.app.decision_review import handle_decision_review
    from server.memory.store import memory_rows_by_identity_keys
    from tests.integration._lineage import as_person

    out, before = await _record(
        org, owner="Ana Ruiz", due=date(2031, 4, 2), decision_maker="Ben Ode"
    )
    ident = (org, NS, AGENT, "-", "-", out.memory_key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    corrected = "Ship the export behind a flag on Friday"
    with as_person(org, [NS], "ana@example.com"):
        review = await handle_decision_review(
            DecisionReviewInput(
                org=org,
                namespace=NS,
                memory_id=str(row.memory_id),
                action="correct",
                if_match_sha256=served_content_sha256(row.value),
                fields=CorrectFields(outcome=corrected),
            )
        )
    assert review.changed and review.confirmation.state == "corrected"
    after = await people.stored(org, out.memory_key)
    assert after["outcome"] == corrected
    reviewed = {f"{field}_basis": "reviewed" for field in ("owner", "due", "decision_maker")}
    assert {k: after.get(k) for k in PEOPLE_KEYS} == {
        **{k: before.get(k) for k in PEOPLE_KEYS},
        **reviewed,
    }
