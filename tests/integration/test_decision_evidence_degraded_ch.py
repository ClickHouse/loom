"""`decision.record` with evidence the server cannot check, on the real schema: the people
fields are stored `asserted`, the answer's `degraded` holds `decision_evidence: unread`,
`next` says to send the evidence again (or, when the org's model calls are switched off,
says so instead), `ignored_args` names no reason, and `people` carries the stored bases.

The operation runs over HTTP in this process, with sign-in off and the evidence model
scripted to fail; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from server.core import pg
from server.llm.customer import ModelCallsDisabled
from tests.integration import _decision_people as people
from tests.integration import _in_process
from tests.integration._decision_people import AGENT, DECISION, NS
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

RESEND = "send `evidence` again"
SWITCHED_OFF = "model calls are switched off for this org"


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A fresh org on this process's client, with every live replica past the people marks."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    if pg.enabled():
        pytest.skip("the cases read the stored records from ClickHouse")
    async with _in_process.stores():
        people.marks(monkeypatch)
        yield unique_org("decision-evidence")


@pytest.mark.parametrize(
    ("failure", "hint"),
    [
        (ConnectionError("provider"), RESEND),
        (TimeoutError("provider"), RESEND),
        ("not the JSON asked for", RESEND),
        (ModelCallsDisabled("model calls are switched off"), SWITCHED_OFF),
    ],
    ids=["failed", "timed-out", "unreadable", "switched-off"],
)
async def test_evidence_the_model_cannot_check_stores_asserted_and_says_so(
    org: str, monkeypatch: pytest.MonkeyPatch, failure: str | BaseException, hint: str
) -> None:
    """Fails when a field whose evidence went unchecked is stored as anything but asserted,
    when the answer leaves `decision_evidence: unread` out of `degraded` or puts a reason in
    `ignored_args`, when `next` tells the caller to send the evidence again where that
    cannot help or leaves that out where it can, or when `people` differs from the record
    stored."""
    uri = await people.meeting(org)
    model = people.evidence_model(monkeypatch, failure)
    body = {
        **DECISION,
        "org": org,
        "namespace": NS,
        "scenario": people.scenario(),
        "owner": "Ana Ruiz",
        "due": "2031-04-02",
        "evidence": [{"source_uri": uri, "turn": 1}],
    }
    async with people.served(monkeypatch) as client:
        out = await people.over_http(client, "decision.record", body)
    assert len(model.prompts) == 1
    assert out["degraded"] == ["decision_evidence: unread"]
    assert out["ignored_args"] == []
    assert hint in out["next"] and (hint == RESEND) == (RESEND in out["next"])
    rec = await people.stored(org, out["memory_key"])
    assert (rec["owner_basis"], rec["due_basis"]) == ("asserted", "asserted")
    assert out["people"] == {
        "decision_maker": AGENT,
        "decision_maker_basis": rec["decision_maker_basis"],
        "owner": rec["owner"],
        "owner_basis": rec["owner_basis"],
        "due": rec["due"],
        "due_basis": rec["due_basis"],
        "unlinked": ["decision_maker", "owner"],
    }


async def test_evidence_that_reads_no_turn_is_no_degradation(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reference to a document that does not exist is read as a failed check,
    or reaches the model: it supports nothing, the field is asserted and nothing is noted."""
    model = people.evidence_model(monkeypatch)
    body = {
        **DECISION,
        "org": org,
        "namespace": NS,
        "scenario": people.scenario(),
        "owner": "Ana Ruiz",
        "evidence": [{"source_uri": "https://zoom.us/rec/none", "turn": 1}],
    }
    async with people.served(monkeypatch) as client:
        out = await people.over_http(client, "decision.record", body)
    assert model.prompts == [] and "degraded" not in out
    assert out["people"]["owner_basis"] == "asserted" and RESEND not in out["next"]
