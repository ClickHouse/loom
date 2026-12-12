"""The draft step of the curator's `assist` pass against a live Loom + ClickHouse: a
question several people asked, which a shared document answers, gets one drafted answer
as a private review candidate. Only an administrator of the namespace reads it, a
person accepts it by its hash, a rejected one is not drafted again, the pass changes no
fact, and two writes of one question leave one row. The accepted fact is graded `cited`
with a reference to the document, and `curator.status` lists it as stale, with a fact
of an accepted proposal that cites a document and a definition taken from one, when the
document holds another title or text or is gone, until the fact's text is saved or the
document's title and text are restored.

The tick runs in-process on the store the server under test writes to, as in
`test_curator_pass`, and asks a scripted model in place of the deployment's, so no test
calls a provider. The review and every read are made over HTTP.
"""

from __future__ import annotations

import asyncio
import functools
import json
import time
import uuid
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import query_tag
from server.knowledge.app import document_state
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.domain import citation_pointer
from server.knowledge.domain.gaps import gap_id, normalize_query
from server.memory.app import curator_citing, curator_drafts, curator_questions, curator_status
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as curator_store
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


def _draft_calls(model: _Model) -> list[str]:
    """The prompts of the model's draft calls for the test's question: those that show
    the question or its document's passage. A tick serves every namespace of the store
    that set a mode, so the same model is also asked for an opinion on each proposal
    that waits in another organization, in a prompt that shows neither."""
    return [p for p in model.prompts if normalize_query(QUESTION) in p or QUOTE in p]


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
    assert set(pointer) == {
        "kind",
        "namespace",
        "key",
        "version",
        "sha256",
        "doc_sha256",
        "recheck",
        "missed",
        "run_id",
    }
    assert (pointer["kind"], pointer["key"]) == ("document", DOC) and pointer["version"] >= 1
    assert (pointer["namespace"], pointer["missed"]) == (team, 0)
    assert len(pointer["sha256"]) == 64 and len(pointer["recheck"]) == 1
    # The hash the document's row stores, over its title and text.
    assert pointer["doc_sha256"] == _head(ch_client, org, team)[1]
    # The pointer says where the quote stands, and holds none of its words.
    assert "refund window" not in evidence and "thirty days" not in evidence
    # One call, which was shown the question and the document's passage.
    (prompt,) = _draft_calls(model)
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
    not make the fact served with `derived` and `cited`."""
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
        (PASS_AGENT, "-", "-", "human:alice", "derived", f"curator:{cid}", "cited", DOC)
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
    assert len(_draft_calls(model)) == 1  # the first pass's: the second made none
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
    assert (row[1], row[3]) == ("pending", gap) and len(_draft_calls(model)) == 1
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


# ---------------------------------------------------------------- a cited document

_HEAD = (
    "SELECT revision, content_sha256, version, title FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_FACT = (
    "SELECT toString(memory_id), grounding, evidence, source_resource_id, tags, status "
    "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND memory_key = {key:String} AND tombstoned_at IS NULL"
)
OTHER_TEXT = "Annual plans are refunded within fourteen days of the day of purchase."


def _head(ch_client: Any, o: _Org, namespace: str, uri: str = DOC) -> tuple[Any, ...]:
    """The document's head row: its revision, stored hash, row version and title."""
    (row,) = ch_client.query(
        _HEAD, parameters={"org": o.org, "ns": namespace, "uri": uri}
    ).result_rows
    return tuple(row)


def _fact(ch_client: Any, o: _Org, namespace: str, key: str) -> tuple[Any, ...]:
    """The live row under `key`: its id, grade, stored citations, source, tags, status."""
    (row,) = ch_client.query(
        _FACT, parameters={"org": o.org, "ns": namespace, "key": key}
    ).result_rows
    return tuple(row)


async def _write_document(o: _Org, namespace: str, content: str, **more: Any) -> None:
    """Write the document at `DOC`: its first text, or other text over it."""
    await o.call("knowledge.add", namespace=namespace, source_uri=DOC, content=content, **more)


async def _stale(o: _Org, namespace: str) -> dict[str, Any]:
    """The `stale` section as the namespace's administrator reads it."""
    served = await o.call("curator.status", namespace=namespace, sections=["stale"])
    return dict(served["stale"])


def _listed(stale: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(i["memory_key"], i["code"], i["ref"]) for i in stale["items"]]


async def _accepted(o: _Org, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A namespace whose drafted answer a person accepted: the namespace and the key of
    the fact the acceptance wrote."""
    team, gap, _ = await _drafted(o, monkeypatch)
    alice = _people(o, team)["alice"]
    listed = await _ok(o, alice, "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    done = await _ok(
        o,
        alice,
        "learnings.review",
        namespace=team,
        candidate_id=entry["candidate_id"],
        decision="promote",
        approved_sha256=entry["content_sha256"],
    )
    assert done["new_status"] == "promoted"
    return team, curator_questions.draft_key(gap)


async def test_other_text_in_the_cited_document_lists_the_fact_as_source_changed(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the accepted draft is not a `cited` row whose reference holds the
    document row's hash, when the fact is listed while the document holds the cited
    text, or when other text does not list it as `source_changed` with its write."""
    team, key = await _accepted(org, monkeypatch)
    memory_id, grounding, evidence, source, _, _ = _fact(ch_client, org, team, key)
    (reference,) = citation_pointer.parse(grounding, evidence, team)
    revision, doc_sha256, _, _ = _head(ch_client, org, team)
    assert (grounding, source) == ("cited", DOC)
    assert (reference["kind"], reference["namespace"], reference["key"]) == ("document", team, DOC)
    assert (reference["version"], reference["doc_sha256"]) == (revision, doc_sha256)
    assert "run_id" not in reference and len(reference["recheck"]) == 1
    assert await _stale(org, team) == {
        "items": [],
        "unavailable": "",
        "partial": None,
        "citing_unavailable": "",
    }

    await _write_document(org, team, OTHER_TEXT)

    stale = await _stale(org, team)
    assert stale["citing_unavailable"] == ""
    (item,) = stale["items"]
    assert (item["memory_id"], item["memory_key"]) == (memory_id, key)
    assert (item["code"], item["title"]) == ("source_changed", "Source document changed")
    assert item["ref"] == f"document:{DOC}"
    served = await org.call("memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
    assert item["apply"]["op"] == "memory.update_by_id"
    assert item["apply"]["args"] == {
        "org": org.org,
        "memory_id": memory_id,
        "if_match_sha256": served["content_sha256"],
    }


async def _cited_proposal(o: _Org, ch_client: Any, namespace: str, key: str) -> str:
    """A fact of the namespace that an accepted proposal with a citation wrote; its id."""
    revision = _head(ch_client, o, namespace)[0]
    proposed = await o.call(
        "memory.set",
        namespace=namespace,
        agent="writer",
        memory_key=key,
        value=VALUE,
        proposed=True,
        citations=[{"ref": {"key": DOC, "version": revision}, "quote": QUOTE}],
    )
    assert proposed["status"] == "proposed", proposed
    alice = _people(o, namespace)["alice"]
    listed = await _ok(o, alice, "memory.proposals", namespace=namespace, memory_keys=[key])
    (proposal,) = listed["proposals"]
    decided = await _ok(
        o,
        alice,
        "memory.proposal_decide",
        namespace=namespace,
        memory_keys=[key],
        decision="accept",
        approved_sha256={key: proposal["content_sha256"]},
    )
    assert decided["decided"] == 1, decided
    return str(proposal["memory_id"])


async def test_an_accepted_proposal_with_citations_goes_stale_the_same_way(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact an accepted proposal wrote with a citation is not listed once
    its document holds other text, or is listed before."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    memory_id = await _cited_proposal(org, ch_client, team, "refunds/annual")
    _, grounding, evidence, _, _, status = _fact(ch_client, org, team, "refunds/annual")
    (reference,) = citation_pointer.parse(grounding, evidence, team)
    assert (status, grounding) == ("active", "cited")
    assert reference["doc_sha256"] == _head(ch_client, org, team)[1]
    assert _listed(await _stale(org, team)) == []

    await _write_document(org, team, OTHER_TEXT)

    stale = await _stale(org, team)
    assert _listed(stale) == [("refunds/annual", "source_changed", f"document:{DOC}")]
    assert stale["items"][0]["memory_id"] == memory_id


async def test_writing_the_same_text_again_or_reindexing_does_not_list_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the same title and content written again, a rechunk, a reindex or a
    metadata update that leaves the title lists the fact, or changes the hash the
    document's row stores."""
    from server.cli.ops import rechunk_namespace

    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    _, cited_sha256, written, _ = _head(ch_client, org, team)

    async def same_again() -> None:
        await _write_document(org, team, ANSWERS, title="Refunds")

    async def rechunk() -> None:
        await rechunk_namespace(org.org, team, source_uri=DOC)

    async def reindex() -> None:
        await org.call(
            "knowledge.update_metadata",
            namespace=team,
            source_uri=DOC,
            tags=["policy"],
            reindex=True,
        )

    async def describe() -> None:
        await org.call(
            "knowledge.update_metadata", namespace=team, source_uri=DOC, description="Refund rules."
        )

    for change in (same_again, rechunk, reindex, describe):
        await change()
        _, sha256, _, title = _head(ch_client, org, team)
        assert (sha256, title) == (cited_sha256, "Refunds"), change.__name__
        assert _listed(await _stale(org, team)) == [], change.__name__
    # The row was written again since the citation: the row version is not the rule.
    assert _head(ch_client, org, team)[2] > written


async def test_a_changed_title_lists_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a metadata update that changes only the title does not list the fact
    as `source_changed`: the stored hash covers the title."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    revision = _head(ch_client, org, team)[0]

    await org.call("knowledge.update_metadata", namespace=team, source_uri=DOC, title="Returns")

    assert _head(ch_client, org, team)[0] == revision
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]


async def test_the_same_revision_written_with_other_text_lists_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the revision number decides: a head that holds the cited revision
    number and another hash lists the fact."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    revision, sha256, version, _ = _head(ch_client, org, team)
    assert _listed(await _stale(org, team)) == []

    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE ("
        "{other:String} AS content_sha256, version + 1 AS version) FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org.org, "ns": team, "uri": DOC, "other": "f" * 64},
    )

    assert _head(ch_client, org, team)[:3] == (revision, "f" * 64, version + 1)
    assert sha256 != "f" * 64
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]


async def test_deleting_the_cited_document_lists_the_fact_as_source_gone(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact whose cited document was deleted is not listed as
    `source_gone` with its title, or reads `source_changed`."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    await _cited_proposal(org, ch_client, team, "refunds/annual")

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)

    (item,) = (await _stale(org, team))["items"]
    assert (item["memory_key"], item["code"], item["ref"]) == (
        "refunds/annual",
        "source_gone",
        f"document:{DOC}",
    )
    assert item["title"] == "Source document gone"
    assert item["apply"]["op"] == "memory.update_by_id"


async def test_a_definition_whose_source_is_the_document_is_listed_the_same_way(
    org: _Org,  # noqa: F811 — the fixture
) -> None:
    """Fails when a definition taken from a document is listed before the document is
    written again, is not listed after, stays listed once a new version of it is
    written, is not `source_gone` once the document is deleted, or stays listed once
    its text is saved after the deletion; or when a definition whose source names no
    document is listed."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)

    async def define(key: str, value: str, source: str) -> None:
        await org.call(
            "memory.set",
            namespace=team,
            agent="-",
            memory_key=key,
            memory_type="definition",
            value=value,
            source_resource_id=source,
        )

    await define("refund window", "The days in which an annual plan is refunded.", DOC)
    await define("grace period", "The days after a missed payment.", f"gap-{uuid.uuid4().hex}")
    assert _listed(await _stale(org, team)) == []

    await _write_document(org, team, OTHER_TEXT)
    listed = ("refund window", "source_changed", f"document:{DOC}")
    assert _listed(await _stale(org, team)) == [listed]

    await define("refund window", "The fourteen days in which an annual plan is refunded.", DOC)
    assert _listed(await _stale(org, team)) == []

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)
    (item,) = (await _stale(org, team))["items"]
    assert (item["memory_key"], item["code"], item["ref"]) == (
        "refund window",
        "source_gone",
        f"document:{DOC}",
    )

    # The write the finding names: the saved version is newer than the deleted head.
    saved = await org.call(
        "memory.update_by_id",
        **item["apply"]["args"],
        value="The fourteen days in which an annual plan was refunded.",
    )
    assert saved["updated"] is True
    assert _listed(await _stale(org, team)) == []


async def test_restoring_the_documents_text_takes_the_fact_off_the_list(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact stays listed after its document holds the title and the text
    as cited again, with nothing written to the fact."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    before = _fact(ch_client, org, team, "refunds/annual")

    await _write_document(org, team, OTHER_TEXT, title="Refunds")
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]
    await _write_document(org, team, ANSWERS, title="Other title")
    assert len((await _stale(org, team))["items"]) == 1

    await _write_document(org, team, ANSWERS, title="Refunds")
    assert _listed(await _stale(org, team)) == []
    assert _fact(ch_client, org, team, "refunds/annual") == before


async def test_saving_the_facts_text_takes_it_off_the_list_and_a_tag_edit_does_not(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a save of the unchanged text leaves the row `cited`, or a tag-only
    save drops the reference."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    memory_id = await _cited_proposal(org, ch_client, team, "refunds/annual")
    await _write_document(org, team, OTHER_TEXT)
    listed = [("refunds/annual", "source_changed", f"document:{DOC}")]
    assert _listed(await _stale(org, team)) == listed
    _, _, evidence, _, _, _ = _fact(ch_client, org, team, "refunds/annual")

    tagged = await org.call("memory.update_by_id", memory_id=memory_id, tags=["reviewed"])
    assert tagged["updated"] is True
    assert _fact(ch_client, org, team, "refunds/annual")[1:5] == (
        "cited",
        evidence,
        "",
        ["reviewed"],
    )
    assert _listed(await _stale(org, team)) == listed

    (item,) = (await _stale(org, team))["items"]
    saved = await org.call("memory.update_by_id", **item["apply"]["args"], value=VALUE)
    assert saved["updated"] is True
    assert _fact(ch_client, org, team, "refunds/annual")[1:5] == ("", "", "", ["reviewed"])
    assert _listed(await _stale(org, team)) == []


def _plant_facts(
    ch_client: Any, o: _Org, namespace: str, count: int, *, prefix: str, **columns: Any
) -> None:
    """Write `count` served, namespace-wide facts as rows, each with `columns`; a
    callable column is given the fact's number. `memory_type` among them is the facts'
    type, `semantic` without it."""
    memory_type = columns.pop("memory_type", "semantic")
    names = [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_type",
        "memory_key",
        "value",
        "version",
        "status",
        *columns,
    ]
    stamp = time.time_ns()
    rows = [
        [
            o.org,
            namespace,
            "writer",
            "-",
            "-",
            memory_type,
            f"{prefix}/{n:05d}",
            json.dumps(f"Fact {n} of {prefix}."),
            stamp + n,
            "active",
            *[c(n) if callable(c) else c for c in columns.values()],
        ]
        for n in range(count)
    ]
    ch_client.insert("loom.memory", rows, column_names=names)


def _cites_missing(n: int) -> str:
    """The stored citations of a fact whose document, numbered `n`, has no row."""
    reference = {
        "kind": "document",
        "key": f"kb://missing-{n}.md",
        "version": 1,
        "sha256": "a" * 64,
        "doc_sha256": "b" * 64,
        "recheck": [],
        "missed": 0,
    }
    return citation_pointer.wrap([reference])


async def test_extracted_rows_do_not_fill_the_scan(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails unless the 3 citing facts among 3,000 extracted facts with a transcript
    quote are listed and nothing is cut: a quoted fact is no part of the scan."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client,
        org,
        team,
        3000,
        prefix="extracted",
        grounding="verbatim",
        evidence="the customer said the plan renews in March",
        source_resource_id="session-transcript",
    )
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "")
    # Newest write first.
    assert _listed(stale) == [
        (f"citing/{n:05d}", "source_gone", f"document:kb://missing-{n}.md") for n in (2, 1, 0)
    ]


async def test_definitions_that_name_no_document_do_not_fill_the_scan(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails unless the 3 citing facts beside 2,100 definitions whose source is a gap
    id are listed and nothing is cut: a definition that names no document row of the
    namespace is no part of the scan."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client,
        org,
        team,
        curator_store.SCAN_CAP + 100,
        prefix="defined",
        memory_type="definition",
        source_resource_id=lambda n: f"gap-{n:08x}",
    )
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "")
    assert _listed(stale) == [
        (f"citing/{n:05d}", "source_gone", f"document:kb://missing-{n}.md") for n in (2, 1, 0)
    ]


def _plant_documents(ch_client: Any, o: _Org, namespace: str, count: int) -> None:
    """Write `count` shared documents of the namespace as rows, in one part, document
    `n` at the address `kb://copy-<n>.md`."""
    stamp = time.time_ns()
    ch_client.insert(
        "loom.documents",
        [
            [o.org, namespace, f"kb://copy-{n:05d}.md", f"Copy {n}", "Text.", stamp + n]
            for n in range(count)
        ],
        column_names=["org", "namespace", "source_uri", "title", "content", "version"],
    )


async def test_the_locate_reads_the_documents_the_definitions_name_and_no_other(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the locate reads the namespace's document rows where no definition
    names one, or reads all of them to find the one a definition names: its read grows
    with the namespace's facts, not with its documents (`system.query_log`)."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    async def located() -> tuple[list[str], int]:
        """The sources of the located rows, and the rows the statement read."""
        tag = f"citing-locate-{uuid.uuid4().hex}"
        with query_tag(tag):
            rows = await curator_store.citing_rows(
                org.org, team, statuses=SERVED_STATUSES, limit=curator_store.SCAN_CAP + 1
            )
        ch_client.command("SYSTEM FLUSH LOGS query_log")
        # The migrations ledger read is left out: once a minute the client makes it inside
        # whichever statement finds its schema guard stale, under that statement's tag
        # (`ch_schema_guard.pending_tables`).
        read = ch_client.query(
            "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
            "AND position(log_comment, {tag:String}) > 0 "
            "AND NOT has(tables, 'loom._migrations')",
            parameters={"tag": tag},
        ).result_rows
        assert len(read) == 1, read
        return [str(r["source_resource_id"]) for r in rows], int(read[0][0])

    # The read counts whole granules of the facts' table, which other namespaces'
    # rows share, so each read is compared with the read before any document: the
    # documents outnumber what a write beside this test adds to those granules.
    _, without = await located()
    documents = 40_000
    _plant_documents(ch_client, org, team, documents)
    sources, read = await located()
    assert sources == ["", "", ""] and read - without < documents // 2, (read, without)

    _plant_facts(
        ch_client,
        org,
        team,
        1,
        prefix="defined",
        memory_type="definition",
        source_resource_id="kb://copy-02500.md",
    )
    # The key range of the one address in each part of the documents' table.
    sources, read = await located()
    assert sources[0] == "kb://copy-02500.md" and len(sources) == 4
    assert read - without < documents // 2, (read, without)


async def test_past_the_cap_only_the_citing_kinds_are_cut(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the locate reads more rows than the cap plus one, when 2,100 citing
    facts are served as a list and not as `too_large`, or when the facts the section
    lists by their tag lose their place."""
    cap = curator_store.SCAN_CAP
    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, cap + 100, prefix="citing", grounding="cited", evidence=_cites_missing
    )
    _plant_facts(ch_client, org, team, 2, prefix="tagged", tags=["source-changed"])

    began = int(time.time()) - 1
    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "too_large")
    assert sorted(_listed(stale)) == [
        ("tagged/00000", "source_changed", ""),
        ("tagged/00001", "source_changed", ""),
    ]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    # Every locate that finished since the call began, this test's among them: the
    # statement returns at most one row over the cap, whatever the namespace holds.
    most, statements = ch_client.query(
        "SELECT max(result_rows), count() FROM system.query_log WHERE type = 'QueryFinish' "
        "AND event_time >= toDateTime({began:UInt32}) AND query NOT LIKE '%system.query_log%' "
        "AND query LIKE {locate:String}",
        parameters={"began": began, "locate": "%grounding, memory_type, source_resource_id%"},
    ).result_rows[0]
    assert statements >= 1 and most == cap + 1, (most, statements)


async def test_a_head_read_that_fails_mid_scan_lists_nothing_of_the_citing_kinds(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a head read that fails on its second list of keys serves the facts
    the first list judged: the section lists no citing fact, says `unavailable`, and
    keeps the facts it lists by their tag."""
    from server.knowledge.store import documents as documents_repo

    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, 12, prefix="citing", grounding="cited", evidence=_cites_missing
    )
    _plant_facts(ch_client, org, team, 1, prefix="tagged", tags=["source-changed"])
    whole, cut = await curator_citing.stale_citing(org.org, team, curator_store.SCAN_CAP)
    assert (len(whole), cut) == (12, False)

    # Lists of a few keys each, and a store that answers the first and fails the second.
    monkeypatch.setattr(
        document_state.ch_params, "chunks", functools.partial(ch_params.chunks, limit=120)
    )
    read = documents_repo.document_heads
    calls: list[list[str]] = []

    async def failing(org_: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        calls.append(uris)
        if len(calls) == 2:
            raise ConnectionError("the store did not answer")
        return await read(org_, namespace, uris, **kw)

    monkeypatch.setattr(documents_repo, "document_heads", failing)
    with pytest.raises(ConnectionError):
        await curator_citing.stale_citing(org.org, team, curator_store.SCAN_CAP)
    assert len(calls) == 2 and 0 < len(calls[0]) < 12

    calls.clear()
    section = await curator_status._stale(org.org, team, 20)
    assert section.citing_unavailable == "unavailable" and len(calls) == 2
    assert [f.code for f in section.listed] == ["source_changed"]
    calls.clear()
    assert await curator_status.count_sections(org.org, team, ["stale"], 20) == {"stale": (1, "")}
