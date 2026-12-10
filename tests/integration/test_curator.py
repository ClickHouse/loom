"""The draft step of the curator's `assist` pass against a live Loom + ClickHouse: a
question several people asked, which a shared document answers, gets one drafted answer
as a private review candidate. Only an administrator of the namespace reads it, a
person accepts it by its hash, a rejected one is not drafted again, the pass changes no
fact, and two writes of one question leave one row.

The tick runs in-process on the store the server under test writes to, as in
`test_curator_pass`, and asks a scripted model in place of the deployment's, so no test
calls a provider. The review and every read are made over HTTP.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import pytest

from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.domain.gaps import gap_id, normalize_query
from server.memory.app import curator_drafts, curator_questions
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.store import learnings as learnings_store
from server.memory.workers import curator as worker
from server.tasks.domain.session_runs import PASS_AGENT, pass_run_id
from tests.integration.test_curator_draft_candidate import _token
from tests.integration.test_curator_pass import (
    ANSWERS,
    QUESTION,
    _asked,
    _asks,
    _document,
    _Model,
    _Org,
    org,  # noqa: F401 — the fixture of a fresh org with the in-process client
)

pytestmark = pytest.mark.asyncio

DOC = "kb://refunds.md"
QUOTE = "The refund window for annual plans is thirty days from the day of purchase."
VALUE = "An annual plan is refunded within thirty days of the day it was bought."
DRAFT = json.dumps({"answer": "fact", "value": VALUE, "quotes": [{"passage": 1, "text": QUOTE}]})
_ROWS = (
    "SELECT toString(candidate_id), status, source_kind, source_resource_id, agent, "
    "memory_key, memory_type, proposed_value, rationale, evidence "
    "FROM loom.learnings_queue FINAL WHERE org = {org:String} AND namespace = {ns:String}"
)
_MEMORY = (
    "SELECT toString(memory_id), version, status, pinned, tombstoned_at, memory_key "
    "FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY memory_id, version"
)


async def _drafted(o: _Org, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, _Model]:
    """A namespace in `assist` mode whose shared document answers a question three
    people asked, after one tick with a model that drafts the answer. Returns the
    namespace, the gap's id and the model."""
    model = _Model(DRAFT)
    _asks(monkeypatch, model)
    monkeypatch.setattr(curator_drafts.llm_client, "get_llm_client", lambda: model)
    team = await o.namespace("assist")
    await _document(o, team, DOC, ANSWERS)
    gap = await _asked(o, team, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    return team, gap, model


def _candidates(ch_client: Any, o: _Org, namespace: str) -> list[tuple[Any, ...]]:
    scope = {"org": o.org, "ns": namespace}
    return [tuple(r) for r in ch_client.query(_ROWS, parameters=scope).result_rows]


def _people(o: _Org, namespace: str) -> dict[str, str]:
    """A token for a person who administers the namespace, a service account that
    does, and a person who only reads it."""
    return {
        "alice": _token(o.org, namespace, "alice", "admin", person=True),
        "robot": _token(o.org, namespace, "sa:curation-bot", "admin", person=False),
        "vik": _token(o.org, namespace, "vik", "viewer", person=True),
    }


async def _post(o: _Org, token: str, op: str, **body: Any) -> Any:
    return await o.client.post(
        f"/v1/{op}", json={"org": o.org, **body}, headers={"Authorization": f"Bearer {token}"}
    )


async def _ok(o: _Org, token: str, op: str, **body: Any) -> dict[str, Any]:
    r = await _post(o, token, op, **body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


async def test_one_question_gets_one_draft_and_only_an_admin_reads_it(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the candidate is not `pending` with the kind, the pointer without
    text and the curator's agent, when a viewer finds it by `learnings.list`, search,
    list or get, or when the admin does not."""
    team, gap, model = await _drafted(org, monkeypatch)
    people = _people(org, team)

    (row,) = _candidates(ch_client, org, team)
    cid, status, kind, resource, agent, key, memory_type, value, rationale, evidence = row
    assert cid == curator_drafts.candidate_id(org.org, team, CURATOR_DRAFT_KIND, gap)
    assert (status, kind, resource, agent) == ("pending", CURATOR_DRAFT_KIND, gap, PASS_AGENT)
    assert (key, memory_type) == (curator_questions.draft_key(gap), "semantic")
    assert json.loads(value) == VALUE
    assert rationale == "Drafted from a shared document; requires admin review."
    pointer = json.loads(evidence)
    assert set(pointer) == {"kind", "key", "version", "sha256", "recheck", "run_id"}
    assert (pointer["kind"], pointer["key"]) == ("document", DOC) and pointer["version"] >= 1
    assert len(pointer["sha256"]) == 64 and len(pointer["recheck"]) == 1
    # The pointer says where the quote stands, and holds none of its words.
    assert "refund window" not in evidence and "thirty days" not in evidence
    # One call, which was shown the question and the document's passage.
    (prompt,) = model.prompts
    assert normalize_query(QUESTION) in prompt and QUOTE in prompt

    (passed,) = await org.passes(team)
    meta = passed["metadata"]
    assert pointer["run_id"] == passed["run_id"]
    assert (passed["status"], meta["outcome"], meta["llm_calls"]) == ("completed", "ok", 1)
    question = curator_questions.question_hash(gap)
    assert meta["questions"]["counts"] == {"draftable": 0, "drafted": 1}
    assert meta["questions"]["by_hash"] == {question: "drafted"}
    assert list(meta["questions"]["shown"]) == [question]
    # The row every viewer reads names no document, question, value or draft key.
    stored = json.dumps(meta)
    for private in (DOC, "refund", VALUE, gap, key):
        assert private not in stored
    served = await org.call("curator.status", namespace=team, sections=["proposals"])
    assert served["last_pass"]["questions"] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 0},
        {"code": "drafted", "title": "An answer was drafted for review", "count": 1},
    ]
    assert {s["code"]: s["met"] for s in served["setup"]}["under_draft_cap"] is True

    # An administrator lists it with the hash a person accepts it by.
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    assert (entry["candidate_id"], entry["proposed_value"]) == (cid, VALUE)
    assert entry["evidence"] == pointer and len(entry["content_sha256"]) == 64

    # A viewer finds it nowhere: it is no fact, and the queue hides it from them.
    vik = people["vik"]
    for source_kind in (None, CURATOR_DRAFT_KIND):
        hidden = await _ok(org, vik, "learnings.list", namespace=team, source_kind=source_kind)
        assert hidden["rows"] == [], hidden
    found = await _ok(org, vik, "memory.search", namespace=team, query=QUESTION, agent="*")
    assert found["results"] == [], found
    listing = await _ok(org, vik, "memory.list", namespace=team, agent="*")
    assert listing["entries"] == [] and listing["total"] == 0, listing
    got = await _post(org, vik, "memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
    assert got.status_code == 404 or not got.json().get("found", True), got.text
    assert VALUE not in got.text


async def test_a_human_admin_accepts_by_hash_and_a_service_account_cannot(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the wrong hash or a service token promotes, or the right hash does
    not make the fact served with `derived` and `verbatim`."""
    team, gap, _ = await _drafted(org, monkeypatch)
    people = _people(org, team)
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    cid, sha = entry["candidate_id"], entry["content_sha256"]
    review = {"namespace": team, "candidate_id": cid, "decision": "promote"}

    by_robot = await _post(org, people["robot"], "learnings.review", **review, approved_sha256=sha)
    assert by_robot.status_code == 403, by_robot.text
    wrong = await _post(
        org, people["alice"], "learnings.review", **review, approved_sha256="b" * 64
    )
    assert wrong.status_code == 409, wrong.text
    assert _candidates(ch_client, org, team)[0][1] == "pending"

    done = await _ok(org, people["alice"], "learnings.review", **review, approved_sha256=sha)
    assert (done["new_status"], done["promoted_to_shared"]) == ("promoted", True)
    key = curator_questions.draft_key(gap)
    fact = ch_client.query(
        "SELECT agent, user_id, session_id, actor, source_class, source_trace, grounding, "
        "source_resource_id FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        parameters={"org": org.org, "ns": team, "key": key},
    ).result_rows
    assert [tuple(r) for r in fact] == [
        (PASS_AGENT, "-", "-", "human:alice", "derived", f"curator:{cid}", "verbatim", DOC)
    ]
    # A viewer is served the accepted fact, under the hash the reviewer approved.
    got = await _ok(
        org, people["vik"], "memory.get", namespace=team, agent=PASS_AGENT, memory_key=key
    )
    assert (got["value"], got["content_sha256"]) == (VALUE, sha)


async def test_a_rejected_draft_is_not_drafted_again(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a second pass writes or calls for the same head or a merged sample,
    or when the rejected draft still counts toward the namespace's open drafts."""
    team, gap, model = await _drafted(org, monkeypatch)
    people = _people(org, team)
    (row,) = _candidates(ch_client, org, team)
    assert await learnings_store.open_curator_drafts(org.org, team, limit=21) == 1
    done = await _ok(
        org,
        people["alice"],
        "learnings.review",
        namespace=team,
        candidate_id=row[0],
        decision="reject",
        reason="The handbook is out of date.",
    )
    assert done["new_status"] == "rejected"
    assert await learnings_store.open_curator_drafts(org.org, team, limit=21) == 0

    # A second pass of the namespace, a second later than the first, on a fleet that has
    # the table of the finding counts, as the tick before it ran.
    (first,) = await org.passes(team)
    await worker._recorded_pass(org.org, team, "assist", int(first["run_id"][4:]) + 1, True)
    second = (await org.passes(team))[-1]
    assert second["run_id"] != first["run_id"]
    questions = second["metadata"]["questions"]
    assert questions["counts"] == {"draftable": 0, "already_drafted": 1}
    assert len(model.prompts) == 1
    ((_, status, *_),) = _candidates(ch_client, org, team)
    assert status == "rejected"
    # The question under another wording, with the decided one among its samples.
    reworded = "how many days until an annual plan can be refunded"
    merged = BuiltGap(gap_id(org.org, team, reworded), reworded, (normalize_query(QUESTION),))
    assert await curator_questions._claimed(org.org, team, merged) == "drafted_other_wording"


async def test_nothing_else_changed(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when any memory row was written, updated, deleted, pinned or graded by the
    pass: the namespace's facts and proposals read the same before and after a pass
    that wrote a draft."""
    model = _Model(DRAFT)
    _asks(monkeypatch, model)
    monkeypatch.setattr(curator_drafts.llm_client, "get_llm_client", lambda: model)
    team = await org.namespace("assist")
    await _document(org, team, DOC, ANSWERS)
    gap = await _asked(org, team, monkeypatch)
    # Facts the pass reads: a pinned one and a plain one.
    await org.call("memory.set", namespace=team, agent="desk", memory_key="pinned", value="Ship on Tuesdays.", pinned=True)  # fmt: skip
    await org.call("memory.set", namespace=team, agent="desk", memory_key="plain", value="The office closes at six.")  # fmt: skip
    scope = {"org": org.org, "ns": team}
    before = ch_client.query(_MEMORY, parameters=scope).result_rows
    assert len(before) == 2
    runs_before = ch_client.query(
        "SELECT count() FROM loom.agent_runs WHERE org = {org:String} AND namespace = {ns:String}",
        parameters=scope,
    ).result_rows[0][0]

    assert (await worker.run_pass())["failed"] == 0

    # The draft landed, so the pass ran every step to its write.
    (row,) = _candidates(ch_client, org, team)
    assert (row[1], row[3]) == ("pending", gap) and len(model.prompts) == 1
    assert ch_client.query(_MEMORY, parameters=scope).result_rows == before
    # The pass's own row is the one run the ledger gained, and it grades nothing.
    runs = ch_client.query(
        "SELECT run_id, agent FROM loom.agent_runs FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters=scope,
    ).result_rows
    assert len(runs) == runs_before + 1
    assert [tuple(r) for r in runs if r[1] == PASS_AGENT] == [(runs[-1][0], PASS_AGENT)]


async def test_two_draft_writes_of_one_question_leave_one_row(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when two writes of one question's draft, made at once outside the pass
    lease, leave two candidates, or when the second does not answer `already_drafted`."""
    team = await org.namespace("assist")
    head = normalize_query(QUESTION)
    gap = BuiltGap(gap_id(org.org, team, head), head, ())
    pointer = {"kind": "document", "key": DOC, "version": 1, "sha256": "a" * 64, "recheck": []}
    started = int(time.time())
    rows = [
        curator_drafts.candidate(
            org.org, team, gap, VALUE, {**pointer, "run_id": pass_run_id(started)}, started
        )
        for _ in range(2)
    ]
    assert rows[0]["candidate_id"] == rows[1]["candidate_id"]
    assert rows[0]["version"] != rows[1]["version"]

    began = time.monotonic()
    answers = await asyncio.gather(*(curator_drafts.write(row, began) for row in rows))

    assert sorted(answers) == ["already_drafted", "drafted"]
    versions = ch_client.query(
        "SELECT count() FROM loom.learnings_queue WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": team},
    ).result_rows[0][0]
    assert versions == 1
    # A third write, after both, answers the same.
    assert await curator_drafts.write(rows[1], began) == "already_drafted"


async def test_the_drafts_section_shows_the_quote_in_its_passage(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a span does not select the quoted text, when the revision differs
    from the draft's pointer, when the hash is not the one `learnings.list` serves,
    when the writer is not the document row's, when a viewer is answered, or when
    the writer of a later revision is served as the writer of the cited one."""
    team, _, _ = await _drafted(org, monkeypatch)
    people = _people(org, team)
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    pointer = entry["evidence"]

    served = await _ok(org, people["alice"], "curator.status", namespace=team, sections=["drafts"])
    drafts = served["drafts"]
    assert (drafts["open"], drafts["cap"], drafts["unavailable"]) == (1, 20, "")
    (draft,) = drafts["items"]
    assert draft["candidate_id"] == entry["candidate_id"]
    assert draft["memory_key"] == entry["memory_key"]
    assert draft["content_sha256"] == entry["content_sha256"]
    assert (draft["source_uri"], draft["revision"]) == (DOC, pointer["version"])
    assert draft["run_id"] == pointer["run_id"]
    # The question is served while the server under test shows the namespace's gaps.
    assert (draft["question"], draft["question_state"]) in (
        (normalize_query(QUESTION), "current"),
        (None, "expired"),
    )
    evidence = draft["evidence"]
    assert (evidence["verdict"], evidence["reason"]) == ("found", "")
    ((start, end),) = evidence["quote_spans"]
    assert evidence["passage"][start:end] == QUOTE
    assert evidence["passage"] == ANSWERS
    # Who wrote the cited revision, as the document's row holds it.
    live = (
        "SELECT actor, source_class, ingested_at, revision FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    )
    scope = {"org": org.org, "ns": team, "uri": DOC}
    ((actor, source_class, ingested_at, revision),) = ch_client.query(
        live, parameters=scope
    ).result_rows
    assert revision == pointer["version"]
    assert actor and (draft["source_actor"], draft["source_class"]) == (actor, source_class)
    assert draft["source_ingested_at"] == ingested_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # `candidate_ids` narrows the list and leaves the count the namespace's.
    cid = entry["candidate_id"]
    named = await _ok(
        org, people["alice"], "curator.status", namespace=team, sections=["drafts"], candidate_ids=[cid]
    )  # fmt: skip
    assert named["drafts"] == drafts
    other = await _ok(
        org,
        people["alice"],
        "curator.status",
        namespace=team,
        sections=["drafts"],
        candidate_ids=[str(uuid.uuid4())],
    )
    assert (other["drafts"]["open"], other["drafts"]["items"]) == (1, [])

    # A viewer is refused the op, so reads neither the draft nor the passage.
    refused = await _post(org, people["vik"], "curator.status", namespace=team, sections=["drafts"])
    assert refused.status_code in (403, 404), refused.text
    assert VALUE not in refused.text and QUOTE not in refused.text

    # The same words written again, spaced differently, are a later revision that the
    # pointer's hash still names: the quote stands in it, and its writer and time are
    # not served beside the revision the draft cites.
    await _document(org, team, DOC, ANSWERS.replace(" ", "  "))
    ((*_, rewritten_as),) = ch_client.query(live, parameters=scope).result_rows
    assert rewritten_as > pointer["version"]
    again = await _ok(org, people["alice"], "curator.status", namespace=team, sections=["drafts"])
    (rewritten,) = again["drafts"]["items"]
    assert rewritten["evidence"] == evidence and rewritten["revision"] == pointer["version"]
    assert (rewritten["source_actor"], rewritten["source_class"]) == ("", "")
    assert rewritten["source_ingested_at"] is None


async def test_a_changed_document_is_reported_as_superseded(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the evidence still reads plainly `found` with no reason after the
    document was replaced, when a passage of the new text is shown beside the draft,
    or when a deleted document does not read `missing`."""
    team, _, _ = await _drafted(org, monkeypatch)
    alice = _people(org, team)["alice"]

    async def evidence() -> dict[str, Any]:
        served = await _ok(org, alice, "curator.status", namespace=team, sections=["drafts"])
        (draft,) = served["drafts"]["items"]
        assert (draft["source_actor"], draft["source_ingested_at"]) == ("", None), draft
        return dict(draft["evidence"])

    await _document(org, team, DOC, "Annual plans are refunded within fourteen days of purchase.")
    unchecked = {"verdict": "unchecked", "passage": "", "quote_spans": []}
    assert await evidence() == {**unchecked, "reason": "superseded"}

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)
    assert await evidence() == {**unchecked, "reason": "missing"}
