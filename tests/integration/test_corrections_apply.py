"""Accepting a correction plan against a real ClickHouse. Who may accept, the hash, a
stale plan, a refused item, the published row and its redaction go through the server
with tokens of distinct people. The failure cases run the handlers in process with the
caller set through the auth seam: an accept killed between an item's write and its
outcome, two reviewers at once, a cancel racing an accept, a claim that expires between
two items, the erasure of the filer and of the accepter, and the largest plan."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.ch import get_client  # noqa: E402
from server.core.datetimes import naive_utc_now  # noqa: E402
from server.core.errors import (  # noqa: E402
    ErasureRunningError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.hashing import served_content_sha256  # noqa: E402
from server.erasure.store import steps_ledgers  # noqa: E402
from server.knowledge.api.models_corrections import (  # noqa: E402
    KnowledgeCorrectionsApplyInput,
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsCloseInput,
)
from server.knowledge.app import citations as citations_app  # noqa: E402
from server.knowledge.app import corrections as corrections_app  # noqa: E402
from server.knowledge.app import corrections_apply, record_writes  # noqa: E402
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput  # noqa: E402
from server.memory.api.models_lifecycle import MemoryProvenanceInput  # noqa: E402
from server.memory.app import write as memory_write  # noqa: E402
from server.memory.app.evidence_reads import handle_memory_provenance  # noqa: E402
from server.memory.app.handlers import handle_memory_get  # noqa: E402
from server.operations.base import Role  # noqa: E402
from tests.integration import test_corrections as corrections_tests  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_corrections import (  # noqa: E402, F401
    HANDBOOK,
    NS,
    WORDS,
    _again,
    _as,
    _cite,
    _fact,
    _fact_and_report,
    _handbook,
    _heads,
    _on_a_fact,
    _open,
    _opened,
    _plan_body,
    _refused,
    _revise,
    _store,
    _stored,
    _submit,
    _versions,
)
from tests.integration.test_knowledge_reports_reads import _Team  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")

# The fixtures of the record's own tests: a connected client, a team and a passed fleet gate.
_ch_connected = corrections_tests._ch_connected
team = corrections_tests.team
rolled_out = corrections_tests.rolled_out

APPLY = "knowledge.corrections.apply"
GET = "knowledge.corrections.get"


def _add(key: str, name: str = "refund", **more: Any) -> dict[str, Any]:
    target = {"memory_key": key, "agent": "cli"}
    item = {"item": name, "action": "add", "target": target}
    return {**item, "value": "Refunds are issued within thirty days.", **more}


async def _awaiting(
    team: _Team, author: str, plan: list[dict[str, Any]], inputs: list[str]
) -> tuple[str, str]:
    """(the id, the plan's hash) of a correction `author` closed with `plan`."""
    cid = await _opened(team, author, inputs)
    got = await _submit(team, author, cid, plan)
    assert got.status_code == 200, got.text
    return cid, str(got.json()["correction"]["plan_sha256"])


async def _one_item(team: _Team, author: str) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """A plan of one `revise` that cites the handbook: its id, hash, fact and document."""
    fact = await _fact(team, author)
    document = await _handbook(team, author)
    cid, sha = await _awaiting(
        team, author, [_revise(fact, citations=[_cite(document)])], [f"memory:{fact['memory_id']}"]
    )
    return cid, sha, fact, document


async def _accept(team: _Team, token: str, cid: str, sha: str) -> Any:
    return await _again(team, token, APPLY, correction_id=cid, approved_sha256=sha)


async def _read(team: _Team, token: str, cid: str) -> dict[str, Any]:
    return dict((await team.call(token, GET, correction_id=cid))["correction"])


async def _row(org: str, namespace: str, key: str) -> dict[str, Any]:
    """The stored head of one memory key, unprojected: the test's own read."""
    rows = await get_client().query_all(
        "SELECT * FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key = {key:String} SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace, "key": key},
    )
    assert len(rows) == 1, rows
    return dict(rows[0])


async def test_the_author_and_a_service_account_cannot_accept(team: _Team) -> None:
    """Fails when the plan's author or a service account publishes, or is refused with
    another reason than `actor` and `service_account`."""
    ann = team.token("ann", "writer")
    cid, sha, fact, _ = await _one_item(team, ann)
    robot = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns],
            roles=["admin"],
            subject=f"sa:{team.name('robot')}",
            is_service_account=True,
        )
    )
    for token, reason in ((team.token("ann", "admin"), "actor"), (robot, "service_account")):
        refused = await _accept(team, token, cid, sha)
        assert _refused(refused) == (403, "AUTH_INSUFFICIENT", reason), refused.text
    # A writer is no admin: the gate refuses before the handler.
    assert (await _accept(team, ann, cid, sha)).status_code == 403
    seen = await _read(team, team.token("ann", "admin"), cid)
    assert (seen["actions"], seen["action_reasons"]) == (["cancel"], {"apply": "actor"})
    assert (await _read(team, robot, cid))["action_reasons"] == {"apply": "service_account"}
    bob = await _read(team, team.token("bob", "admin"), cid)
    assert (bob["actions"], bob["action_reasons"]) == (["cancel", "apply"], {})
    # A sentinel write lands; the fact and the plan are as they were.
    await _fact(team, ann, key="pricing/sentinel", value="Seats are billed yearly.")
    head = (await _heads(team.org, team.ns))[cid]
    assert (head["version"], head["plan_state"], head["outcomes"]) == (2, "awaiting_review", "[]")
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert now["version_text"] == fact["version_text"]


async def test_the_filer_cannot_accept_a_plan_that_rests_only_on_their_report(team: _Team) -> None:
    """Fails when the filer of the only report an item rests on accepts it, or is refused
    on a plan whose item holds a citation that was found."""
    ann, ben = team.token("ann", "admin"), team.token("ben", "admin")
    fact = await _fact(team, ann)
    other = await _fact(team, ann, key="pricing/seat", value="A seat is $3 a month.")
    document = await _handbook(team, ann)
    filed = await team.call(
        ben,
        "knowledge.reports.submit",
        agent="cli",
        kind="incorrect",
        target_kind="memory",
        target_key="pricing/plan",
        problem="The price is wrong.",
    )
    report = f"report:{filed['report_id']}"
    cid, sha = await _awaiting(
        team, ann, [_revise(fact, supports=[report])], [f"memory:{fact['memory_id']}"]
    )
    refused = await _accept(team, ben, cid, sha)
    assert _refused(refused) == (403, "AUTH_INSUFFICIENT", "filer"), refused.text
    assert (await _read(team, ben, cid))["action_reasons"] == {"apply": "filer"}
    cited, cited_sha = await _awaiting(
        team,
        ann,
        [
            _revise(
                other,
                value="A seat is $4 a month.",
                supports=[report],
                citations=[_cite(document)],
            )
        ],
        [f"memory:{other['memory_id']}"],
    )
    accepted = await _accept(team, ben, cited, cited_sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied"
    # Someone else accepts the plan the filer could not.
    cat = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert cat.status_code == 200 and cat.json()["correction"]["plan_state"] == "applied"


async def test_a_wrong_hash_is_refused_with_the_current_one(team: _Team) -> None:
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, _ = await _one_item(team, ann)
    refused = await _accept(team, bob, cid, "0" * 64)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "plan_sha256"), refused.text
    assert refused.json()["detail"]["current_sha256"] == sha
    missing = await _accept(team, bob, cid[:-2] + "09", sha)
    assert missing.status_code == 404, missing.text
    assert (await _heads(team.org, team.ns))[cid]["version"] == 2
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert now["version_text"] == fact["version_text"]


async def test_an_edited_source_makes_the_plan_stale_and_writes_nothing(team: _Team) -> None:
    """Fails when a memory row changed, the plan is not `stale`, or a later accept is
    not refused with that state."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, document = await _one_item(team, ann)
    await _handbook(team, ann, text=HANDBOOK.replace("twelve", "fourteen"))
    refused = await _accept(team, bob, cid, sha)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "stale"), refused.text
    detail = refused.json()["detail"]
    assert (detail["plan_state"], detail["items"]) == (
        "stale",
        [{"item": "price", "reason": "superseded"}],
    )
    seen = await _read(team, bob, cid)
    assert (seen["plan_state"], seen["applied_items"], seen["decided_by"]) == (
        "stale",
        0,
        team.name("bob"),
    )
    (outcome,) = seen["outcomes"]
    assert (outcome["item"], outcome["state"], outcome["reason"]) == (
        "price",
        "stale",
        "superseded",
    )
    assert seen["action_reasons"] == {"cancel": "state", "apply": "state"}
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (now["version_text"], now["value"]) == (fact["version_text"], fact["value"])
    again = await _accept(team, bob, cid, sha)
    assert _refused(again) == (409, "PRECONDITION_FAILED", "state"), again.text
    assert again.json()["detail"]["plan_state"] == "stale"
    assert (await _heads(team.org, team.ns))[cid]["version"] == 3


async def test_a_moved_target_makes_the_plan_stale(team: _Team) -> None:
    """Fails when a plan whose row was written again, or whose free key was taken, is
    published, or names another reason than `target_changed` and `key_holds_row`."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [_revise(fact, citations=cited), _add("pricing/refund", citations=cited)]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    moved = await _fact(team, ann, value="The plan is $11 a month.")
    taken = await _fact(team, ann, key="pricing/refund", value="No refunds.")
    refused = await _accept(team, bob, cid, sha)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "stale"), refused.text
    assert refused.json()["detail"]["items"] == [
        {"item": "price", "reason": "target_changed"},
        {"item": "refund", "reason": "key_holds_row"},
    ]
    for key, held in (("pricing/plan", moved), ("pricing/refund", taken)):
        now = await team.call(ann, "memory.get", agent="cli", memory_key=key)
        assert now["version_text"] == held["version_text"]
    assert (await _read(team, bob, cid))["plan_state"] == "stale"


async def test_a_reviewer_without_source_access_is_refused_and_the_plan_stays_open(
    team: _Team,
) -> None:
    """Fails when the refusal names the document, the plan's state changed, or a
    reviewer who reads the document cannot accept afterwards."""
    other = f"elsewhere-{team.tag}"

    def wide(who: str, role: str) -> str:
        return str(
            team.mint(
                org=team.org,
                namespaces=[team.ns, other],
                roles=[role],
                subject=team.name(who),
                is_service_account=False,
            )
        )

    ann = wide("ann", "writer")
    fact = await _fact(team, ann, user_id="u1")
    document = await _handbook(team, ann, uri="docs/elsewhere-only.md", namespace=other)
    plan = [_revise(fact, citations=[_cite(document, namespace=other)])]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    refused = await _accept(team, team.token("bob", "admin"), cid, sha)
    assert _refused(refused) == (403, "AUTH_INSUFFICIENT", "citation_unreadable"), refused.text
    assert refused.json()["detail"]["item"] == "price"
    assert not any(part in refused.text for part in (document["uri"], other, "clause0"))
    head = (await _heads(team.org, team.ns))[cid]
    assert (head["version"], head["plan_state"], head["outcomes"]) == (2, "awaiting_review", "[]")
    accepted = await _accept(team, wide("cat", "admin"), cid, sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied"


async def test_a_second_accept_answers_applied_with_the_first_accepts_revision(team: _Team) -> None:
    """Fails when an item's `memory_id` or `version` differs between the two answers,
    the plan is not `applied`, or the second accept wrote a row."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, fact, _ = await _one_item(team, ann)
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    (outcome,) = answer["outcomes"]
    assert answer["correction"]["outcomes"] == answer["outcomes"]
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "applied",
        1,
    )
    assert (outcome["item"], outcome["state"], outcome["memory_id"]) == (
        "price",
        "applied",
        fact["memory_id"],
    )
    published = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (published["version_text"], published["content_sha256"], published["value"]) == (
        outcome["version_text"],
        outcome["content_sha256"],
        "The plan is $12 a month.",
    )
    second = await _accept(team, team.token("cat", "admin"), cid, sha)
    assert _refused(second) == (409, "PRECONDITION_FAILED", "state"), second.text
    detail = second.json()["detail"]
    assert (detail["plan_state"], detail["outcomes"]) == ("applied", [outcome])
    after = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert after["version_text"] == published["version_text"]
    assert (await _heads(team.org, team.ns))[cid]["version"] == 3


@pytest.mark.parametrize("plan_state", ["rejected", "stale", "applied", ""])
async def test_accept_on_a_rejected_stale_or_applied_plan_writes_nothing(
    team: _Team, plan_state: str
) -> None:
    """Fails when a plan that takes no decision, or a correction with no plan, is
    accepted or written to."""
    bob = team.token("bob", "admin")
    row = _stored(team.org, team.ns, 7, opened_by=f"human:{team.name('ann')}")
    row |= {"state": "closed", "result": "awaiting_review", "plan_state": plan_state}
    if not plan_state:
        row |= {"result": "no_correction_needed"}
    await _store([row])
    refused = await _accept(team, bob, row["correction_id"], "a" * 64)
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "state"), refused.text
    detail = refused.json()["detail"]
    assert (detail["state"], detail.get("plan_state", "")) == ("closed", plan_state)
    # A sentinel write lands; the correction holds the one version it had.
    await _fact(team, bob, key="pricing/sentinel", value="Seats are billed yearly.")
    assert [v["version"] for v in await _versions(team.org, team.ns)] == [1]


async def test_the_published_row_names_the_correction_the_citation_and_the_reviewer(
    team: _Team,
) -> None:
    """Fails when `memory.provenance` lacks the trace, the cited document or the
    reviewer's actor, the class is not `derived`, or the row's grade is not `cited`."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [_revise(fact, citations=cited), _add("pricing/refund", citations=cited)]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    for key, name in (("pricing/plan", "price"), ("pricing/refund", "refund")):
        served = await team.call(bob, "memory.provenance", agent="cli", memory_key=key)
        assert (
            served["source_trace"],
            served["actor"],
            served["source_class"],
            served["source_resource_id"],
        ) == (f"correction:{cid}:{name}", f"human:{team.name('bob')}", "derived", document["uri"])
        row = await _row(team.org, team.ns, key)
        assert (row["agent"], row["user_id"], row["session_id"]) == ("cli", "-", "-")
        assert row["grounding"] == "cited"
        (kept,) = json.loads(row["evidence"])["citations"]
        assert (kept["key"], kept["version"]) == (document["uri"], document["revision"])
        assert "twelve" not in row["evidence"]


async def test_a_revise_item_keeps_the_rows_pin_tags_and_validity(team: _Team) -> None:
    """Fails when the published version lost the row's pin, tags or validity bounds."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/pinned"}
    start = naive_utc_now().replace(microsecond=0)
    bounds = {
        "valid_at": start.isoformat(),
        "valid_to": (start + timedelta(days=365)).isoformat(),
    }
    await team.call(
        ann, "memory.pin", **key, value="The plan is $10 a month.", tags=["price"], **bounds
    )
    fact = await team.call(ann, "memory.get", **key)
    assert fact["pinned"] is True and fact["tags"] == ["price"]
    cid, sha = await _awaiting(
        team, ann, [_revise(fact, citations=[_cite(document)])], [f"memory:{fact['memory_id']}"]
    )
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["correction"]["plan_state"] == "applied", accepted.text
    now = await team.call(ann, "memory.get", **key)
    assert (now["value"], now["pinned"], now["tags"]) == (
        "The plan is $12 a month.",
        True,
        ["price"],
    )
    assert (now["valid_at"], now["valid_to"]) == (fact["valid_at"], fact["valid_to"])
    assert now["memory_id"] == fact["memory_id"]


async def test_a_later_search_serves_the_corrected_revision(team: _Team) -> None:
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    assert (await _accept(team, bob, cid, sha)).status_code == 200
    deadline = time.monotonic() + 30
    while True:
        found = await team.call(ann, "memory.search", agent="cli", query="what the plan costs")
        values = [
            hit["content_excerpt"]
            for hit in found["results"]
            if hit["memory_key"] == "pricing/plan"
        ]
        if values or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.5)
    assert len(values) == 1 and "The plan is $12 a month." in values[0], found
    assert "$10" not in json.dumps(found)


async def test_a_refused_item_is_recorded_and_the_rest_are_published(team: _Team) -> None:
    """Fails when the plan is not `partly_applied` with the refusal's code, the outcome
    stores the pattern's reason, a published item is written twice, or a repeat after
    the pattern is removed leaves the item."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    cited = [_cite(document)]
    plan = [
        _add("pricing/a", "a", value="Annual plans are billed in January.", citations=cited),
        _add("pricing/b", "b", value="The mark is zq-banned-phrase here.", citations=cited),
        _add("pricing/c", "c", value="Students get a discount of ten percent.", citations=cited),
    ]
    fact = await _fact(team, ann)
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    banned = await team.call(
        bob,
        "blacklist.add",
        pattern="zq-banned-phrase",
        pattern_type="substring",
        scope="namespace",
        reason="consent",
        created_by="bob",
    )
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    answer = first.json()
    assert (answer["correction"]["plan_state"], answer["correction"]["applied_items"]) == (
        "partly_applied",
        2,
    )
    states = {o["item"]: (o["state"], o["code"]) for o in answer["outcomes"]}
    assert states == {"a": ("applied", ""), "b": ("refused", "BLACKLISTED"), "c": ("applied", "")}
    # The pattern's reason is its author's text: the outcome holds the code alone.
    assert [o["reason"] for o in answer["outcomes"]] == ["", "", ""]
    assert "consent" not in json.dumps((await _heads(team.org, team.ns))[cid], default=str)
    assert answer["correction"]["actions"] == ["cancel", "apply"]
    gone = await team.send(ann, "memory.get", agent="cli", memory_key="pricing/b")
    assert gone.json()["found"] is False
    await team.call(bob, "blacklist.remove", pattern_id=banned["pattern_id"])
    second = await _accept(team, bob, cid, sha)
    assert second.status_code == 200, second.text
    again = second.json()
    assert again["correction"]["plan_state"] == "applied"
    by_item = {o["item"]: o for o in again["outcomes"]}
    assert [o["item"] for o in again["outcomes"]] == ["a", "b", "c"]
    assert by_item["b"]["state"] == "applied"
    for name in ("a", "c"):
        before = next(o for o in answer["outcomes"] if o["item"] == name)
        assert by_item[name] == before


async def test_a_callers_write_with_the_correction_trace_is_refused(team: _Team) -> None:
    ann = team.token("ann", "writer")
    trace = "correction:cor-0123456789abcdef0123-01:price"
    one = await team.send(
        ann, "memory.set", agent="cli", memory_key="pricing/x", value="x", source_trace=trace
    )
    many = await team.send(
        ann,
        "memory.bulk_set",
        agent="cli",
        items=[{"memory_key": "pricing/y", "value": "y", "source_trace": trace}],
    )
    assert (one.status_code, many.status_code) == (422, 422), (one.text, many.text)
    for key in ("pricing/x", "pricing/y"):
        got = await team.send(ann, "memory.get", agent="cli", memory_key=key)
        assert got.json()["found"] is False


async def test_redacting_the_published_version_blanks_the_plan_item(team: _Team) -> None:
    """Fails when `get` still serves the item's value, a stage reason, the closing
    reason or the hash changed after the published version was redacted."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    fact = await _fact(team, ann)
    document = await _handbook(team, ann)
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    stage = {"correction_id": cid, "stage": "read", "outcome": "skipped", "reason": "It says $12."}
    assert (await _again(team, ann, "knowledge.corrections.checkpoint", **stage)).status_code == 200
    got = await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    sha = got.json()["correction"]["plan_sha256"]
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    await _fact(team, ann, value="The plan is $15 a month.")
    scrubbed = await team.call(
        bob,
        "memory.redact",
        memory_id=outcome["memory_id"],
        version=outcome["version_text"],
        reason="wrong text",
    )
    assert scrubbed["redacted"] is True
    seen = await _read(team, bob, cid)
    (item,) = seen["plan"]
    assert (item["proposed"], item["redacted"]) == (None, True)
    assert (seen["reason"], [s["reason"] for s in seen["stages"]]) == ("", [""])
    assert (seen["plan_sha256"], seen["plan_state"]) == (sha, "applied")
    assert "$12" not in json.dumps((await _heads(team.org, team.ns))[cid], default=str)


async def test_redacting_a_version_the_published_one_copies_blanks_the_plan_item(
    team: _Team,
) -> None:
    """Fails when a redaction that scrubs the published version as a later copy of the
    version it names leaves the item's value in the correction. The plan adds a text at
    a key whose expired row held the same text, so the published version follows it
    under the same id."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    document = await _handbook(team, ann)
    fact = await _fact(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/refund"}
    text = "Refunds are issued within thirty days."
    expired = await team.call(ann, "memory.set", **key, value=text, ttl_seconds=1)
    for _ in range(40):
        if not (await team.call(ann, "memory.get", **key))["found"]:
            break
        await asyncio.sleep(0.25)
    plan = [_add("pricing/refund", value=text, citations=[_cite(document)])]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    accepted = await _accept(team, bob, cid, sha)
    assert accepted.status_code == 200, accepted.text
    (outcome,) = accepted.json()["outcomes"]
    assert (outcome["state"], outcome["memory_id"]) == ("applied", expired["memory_id"])
    await team.call(ann, "memory.set", **key, value="Refunds take sixty days.")
    scrubbed = await team.call(
        bob,
        "memory.redact",
        memory_id=expired["memory_id"],
        version=str(expired["version"]),
        reason="wrong text",
    )
    assert scrubbed["redacted"] is True
    (item,) = (await _read(team, bob, cid))["plan"]
    assert (item["proposed"], item["redacted"]) == (None, True)
    assert "thirty days" not in (await _heads(team.org, team.ns))[cid]["plan"]


async def test_accept_is_not_served_over_mcp(team: _Team) -> None:
    """Fails when the tool list carries the op or a call by name reaches it."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    headers = {"Authorization": f"Bearer {bob}", "Accept": "application/json"}
    listed = await team.http.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
    )
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert not any("corrections_apply" in name for name in names)
    body = {"org": team.org, "namespace": team.ns, "correction_id": cid, "approved_sha256": sha}
    for name, arguments in (
        ("loom_op", {"op": APPLY, "arguments": body}),
        ("loom_knowledge_corrections_apply", body),
    ):
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        answer = (await team.http.post("/mcp", json=call, headers=headers)).json()
        refused = answer.get("result") or {}
        assert refused.get("isError") is True or "error" in answer, answer
        if name == "loom_op":
            assert refused["structuredContent"]["code"] == "OP_NOT_ON_MCP", answer
    assert (await _heads(team.org, team.ns))[cid]["plan_state"] == "awaiting_review"
    # A host's own step stays callable.
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": GET, "arguments": body}},
    }
    read = (await team.http.post("/mcp", json=call, headers=headers)).json()["result"]
    assert read.get("isError") is not True, read


# In process: the caller is set through the auth seam, so one test is two people.


async def _plan_in_process(
    monkeypatch: pytest.MonkeyPatch, org: str, *, add: bool = False
) -> tuple[str, str, Any]:
    """A plan alice submitted, in process: its id, its hash and the fact it is about.
    The plan revises the fact, and with `add` then adds a row, each resting on a report."""
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    body = _plan_body(org, cid, memory, supports=[f"report:{report}"])
    if add:
        extra = {
            "item": "refund",
            "action": "add",
            "target": {"memory_key": "pricing/refund", "agent": "cli"},
            "value": "Refunds are issued within thirty days.",
            "supports": [f"report:{report}"],
        }
        body = KnowledgeCorrectionsCloseInput(
            **body.model_dump(exclude={"plan"}),
            plan=[*(i.model_dump() for i in body.plan or []), extra],
        )
    closed = await corrections_app.handle_knowledge_corrections_close(body)
    return cid, closed.correction.plan_sha256, memory


async def _apply(org: str, cid: str, sha: str) -> Any:
    return await corrections_apply.handle_knowledge_corrections_apply(
        KnowledgeCorrectionsApplyInput(
            org=org, namespace=NS, correction_id=cid, approved_sha256=sha
        )
    )


async def _history(org: str, key: str) -> list[dict[str, Any]]:
    """Every stored version of one memory key that an accept published."""
    rows = await get_client().query_all(
        "SELECT version, source_trace, toString(content_sha256) AS content_sha256"
        " FROM loom.memory_versions"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND startsWith(source_trace, 'correction:') ORDER BY version"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "key": key},
    )
    return [dict(r) for r in rows]


@pytest.mark.usefixtures("rolled_out")
@pytest.mark.parametrize("killed", ["price", "refund"])
async def test_an_accept_killed_between_an_items_write_and_its_outcome_resumes_without_a_second_write(
    monkeypatch: pytest.MonkeyPatch, killed: str
) -> None:
    """Fails when the retry of an accept whose outcome insert failed after a `revise`
    or an `add` item's write goes `stale`, writes the item a second time, or leaves the
    other item unpublished."""
    org = unique_org("corrk")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    store = record_writes.fenced_insert
    failed = []

    async def dies_once(row: dict[str, Any], *args: Any, **kw: Any) -> None:
        # The process stops after the item's memory write and before its outcome is sent.
        last = json.loads(row["outcomes"])[-1]["item"]
        if last == killed and not failed:
            failed.append(last)
            raise ConnectionError("the process was killed")
        await store(row, *args, **kw)

    monkeypatch.setattr(record_writes, "fenced_insert", dies_once)
    with pytest.raises(ConnectionError):
        await _apply(org, cid, sha)
    assert failed == [killed]
    retried = await _apply(org, cid, sha)
    assert retried.correction.plan_state == "applied"
    assert [(o.item, o.state) for o in retried.outcomes] == [
        ("price", "applied"),
        ("refund", "applied"),
    ]
    for key, name in (("pricing/plan", "price"), ("pricing/refund", "refund")):
        (written,) = await _history(org, key)
        outcome = next(o for o in retried.outcomes if o.item == name)
        assert (written["version"], written["content_sha256"]) == (
            outcome.version,
            outcome.content_sha256,
        )


@pytest.mark.usefixtures("rolled_out")
async def test_two_reviewers_accepting_at_once_publish_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key holds two versions with the item's trace after two accepts ran
    at once."""
    org = unique_org("corrt")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    answers = await asyncio.gather(
        *(_apply(org, cid, sha) for _ in range(2)), return_exceptions=True
    )
    done = [a for a in answers if not isinstance(a, Exception)]
    assert done, answers
    for late in (a for a in answers if isinstance(a, Exception)):
        # The second waited for the claim and found the plan applied, or did not get it.
        assert isinstance(late, PreconditionFailedError | OverloadedError), late
    assert done[0].correction.plan_state == "applied"
    for key in ("pricing/plan", "pricing/refund"):
        assert len(await _history(org, key)) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_cancel_racing_accept_leaves_one_final_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the plan ends both rejected and applied, or a rejected plan published
    a row."""
    org = unique_org("corrr")
    cid, sha, _ = await _plan_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    cancel = corrections_app.handle_knowledge_corrections_cancel(
        KnowledgeCorrectionsCancelInput(org=org, namespace=NS, correction_id=cid, reason=WORDS)
    )
    accepted, cancelled = await asyncio.gather(
        _apply(org, cid, sha), cancel, return_exceptions=True
    )
    head = (await _heads(org, NS))[cid]
    published = await _history(org, "pricing/plan")
    if head["plan_state"] == "rejected":
        assert isinstance(accepted, PreconditionFailedError | OverloadedError), accepted
        assert not published and head["applied_items"] == 0
    else:
        assert head["plan_state"] == "applied" and len(published) == 1
        assert isinstance(cancelled, PreconditionFailedError | OverloadedError), cancelled


@pytest.mark.usefixtures("rolled_out")
async def test_a_claim_that_expires_between_items_keeps_the_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first item's outcome is lost, the answer is not 503, or the retry
    does not publish the second item once."""
    org = unique_org("corrx")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    # A shorter claim, so its share of work runs out while the second write waits.
    monkeypatch.setattr(corrections_apply, "CLAIM_TTL_S", 30.0)
    set_row = memory_write.handle_memory_set
    slow = []

    async def outlasts_the_claim(input: MemorySetInput) -> Any:
        if input.memory_key == "pricing/refund" and not slow:
            slow.append(input.memory_key)
            # Never answers: the claim's own bound cuts the write off.
            await asyncio.Event().wait()
        return await set_row(input)

    monkeypatch.setattr(memory_write, "handle_memory_set", outlasts_the_claim)
    with pytest.raises(OverloadedError) as cut:
        await _apply(org, cid, sha)
    assert cut.value.status_code == 503 and slow == ["pricing/refund"]
    head = (await _heads(org, NS))[cid]
    assert (head["plan_state"], head["applied_items"]) == ("partly_applied", 1)
    assert [o["item"] for o in json.loads(head["outcomes"])] == ["price"]
    retried = await _apply(org, cid, sha)
    assert retried.correction.plan_state == "applied"
    assert len(await _history(org, "pricing/refund")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_an_erasure_in_flight_refuses_the_accept_before_any_item_is_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an accept that an erasure reaching the correction refuses has written
    a memory row or an outcome, or does not ask about the people the row names and the
    reviewer."""
    org = unique_org("corre")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    asked = []

    async def running(org: str, namespace: str, since_s: int, people: set[str] | None) -> bool:
        asked.append(people)
        return True

    monkeypatch.setattr("server.knowledge.app.gaps.erasure_since", running)
    with pytest.raises(ErasureRunningError):
        await _apply(org, cid, sha)
    assert asked == [{"alice", "bob"}]
    for key in ("pricing/plan", "pricing/refund"):
        assert await _history(org, key) == []
    head = (await _heads(org, NS))[cid]
    assert (head["plan_state"], head["outcomes"]) == ("awaiting_review", "[]")


@pytest.mark.usefixtures("rolled_out")
async def test_the_published_row_outlives_the_corrections_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when erasing the filer a plan rests on removes the published row, leaves
    the correction, or makes `memory.provenance` fail."""
    org = unique_org("corro")
    cid, sha, _ = await _plan_in_process(monkeypatch, org)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    assert (await _apply(org, cid, sha)).correction.plan_state == "applied"
    await steps_ledgers.delete_corrections_by_user(org, ["alice"])
    assert cid not in await _heads(org, NS)
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    row = await handle_memory_get(MemoryGetInput(**key))
    assert (row.found, row.value, row.actor) == (True, "The plan is $12 a month.", "human:bob")
    served = await handle_memory_provenance(MemoryProvenanceInput(**key))
    assert served.source_trace == f"correction:{cid}:price"


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_accepter_clears_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the erasure of a person who accepted items of the plan, in its first
    accept or a later one, deletes the correction or leaves their name on it, or when a
    redaction stores the name of the person who made it."""
    org = unique_org("corrn")
    cid, sha, _ = await _plan_in_process(monkeypatch, org, add=True)
    set_row = memory_write.handle_memory_set
    refused = []

    async def refuses_once(input: MemorySetInput) -> Any:
        if input.memory_key == "pricing/refund" and not refused:
            refused.append(input.memory_key)
            raise PreconditionFailedError("the key is held")
        return await set_row(input)

    monkeypatch.setattr(memory_write, "handle_memory_set", refuses_once)
    _as(monkeypatch, org, "bob", Role.ADMIN)
    first = (await _apply(org, cid, sha)).correction
    assert (first.plan_state, first.decided_by) == ("partly_applied", "bob")
    # A second admin accepts the item the first accept left refused.
    _as(monkeypatch, org, "carol", Role.ADMIN)
    second = (await _apply(org, cid, sha)).correction
    assert (second.plan_state, second.decided_by) == ("applied", "carol")
    # A third admin's redaction of the published text names nobody new.
    _as(monkeypatch, org, "erin", Role.ADMIN)
    text = served_content_sha256("The plan is $12 a month.")
    await corrections_app.redact_item(org, NS, cid, "price", text)
    head = (await _heads(org, NS))[cid]
    assert [i["value"] for i in json.loads(head["plan"]) if i["item"] == "price"] == [None]
    assert "erin" not in json.dumps(head, default=str)
    for person in ("carol", "bob"):
        await steps_ledgers.delete_corrections_by_user(org, [person])
        for _ in range(120):
            if person not in json.dumps(await _versions(org, NS), default=str):
                break
            await asyncio.sleep(0.25)
    versions = [v for v in await _versions(org, NS) if v["correction_id"] == cid]
    assert versions and versions[-1]["plan_state"] == "applied"
    assert all(v["decided_by"] == "" for v in versions)
    stored = json.dumps(versions, default=str)
    assert not any(person in stored for person in ("bob", "carol", "erin")), stored


@pytest.mark.usefixtures("rolled_out")
async def test_ten_items_with_fifty_citations_take_one_citation_check_a_call(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept of 10 items and 50 citations makes more than one citation
    check a call, does not end `applied`, or leaves a key whose versions hold another
    row, text or trace than the one its outcome names, from that outcome's version on.
    An accept cut off at its claim's share is sent again, as its caller does; no
    wall-clock bound is asserted here."""
    ann = team.token("ann", "writer")
    document = await _handbook(team, ann)
    fact = await _fact(team, ann)
    plan = [
        _add(
            f"pricing/wide-{n}",
            f"item-{n}",
            value=f"Tier {n} costs {n + 20} dollars for each seat every month.",
            citations=[_cite(document)] * 5,
        )
        for n in range(10)
    ]
    cid, sha = await _awaiting(team, ann, plan, [f"memory:{fact['memory_id']}"])
    check = citations_app.check_citations
    checks = []

    async def counted(*args: Any, **kw: Any) -> Any:
        checks.append(len(args[2]))
        return await check(*args, **kw)

    monkeypatch.setattr(citations_app, "check_citations", counted)
    monkeypatch.setattr(
        "server.auth.context.current_auth",
        lambda: _person(team, "bob"),
    )
    body = KnowledgeCorrectionsApplyInput(
        org=team.org, namespace=team.ns, correction_id=cid, approved_sha256=sha
    )
    answer = None
    for _ in range(10):
        try:
            answer = await corrections_apply.handle_knowledge_corrections_apply(body)
            break
        except OverloadedError:
            continue
    assert answer is not None, checks
    assert answer.correction.plan_state == "applied" and answer.correction.applied_items == 10
    assert checks and all(n == 50 for n in checks), checks
    outcomes = {o.item: o for o in answer.outcomes}
    for n in range(10):
        # The items are near twins: a later item's write marks an earlier row as
        # conflicting, which stores a further version of the same row and text.
        rows = await get_client().query_all(
            "SELECT version, source_trace, toString(memory_id) AS memory_id,"
            " toString(content_sha256) AS content_sha256 FROM loom.memory_versions"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
            " ORDER BY version SETTINGS select_sequential_consistency = 1",
            params={"org": team.org, "ns": team.ns, "key": f"pricing/wide-{n}"},
        )
        outcome = outcomes[f"item-{n}"]
        written = {(r["source_trace"], r["memory_id"], r["content_sha256"]) for r in rows}
        assert written == {
            (f"correction:{cid}:item-{n}", outcome.memory_id, outcome.content_sha256)
        }, rows
        assert rows[0]["version"] == outcome.version, rows


def _person(team: _Team, who: str) -> Any:
    from server.auth.jwt import AuthInfo

    return AuthInfo(
        subject=team.name(who),
        org=team.org,
        namespaces=(team.ns,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


@pytest.mark.skipif(
    os.environ.get("LOOM_STORAGE_AUTHORITY") != "postgres",
    reason="runs under the Postgres memory authority",
)
async def test_accept_under_the_postgres_authority_publishes_once(team: _Team) -> None:
    """Fails when, with Postgres holding live memory, an accept and its repeat leave the
    key at another revision than the one the first accept answered."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, sha, _, _ = await _one_item(team, ann)
    first = await _accept(team, bob, cid, sha)
    assert first.status_code == 200, first.text
    (outcome,) = first.json()["outcomes"]
    second = await _accept(team, bob, cid, sha)
    assert second.json()["detail"]["outcomes"] == [outcome], second.text
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert (now["version_text"], now["value"]) == (
        outcome["version_text"],
        "The plan is $12 a month.",
    )
