"""knowledge.suites.decision_label on the real schema: two writers of a namespace claim the
sampled meetings of its open task and label them, agree on one and disagree on the other,
which a third writer then adjudicates, and the task's progress counts it; three claims
racing for the last seat seat two; a label carrying words, a service account and a call
with no open task are refused; a writer of another namespace is refused as for a
namespace that holds nothing; and a privacy removal of a labelled document takes its
claim and label rows with it.

Documents and the removal run in-process; the op goes to the server. Skips without
LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration.test_decision_strata_draw import RULE, _namespace, _person
from tests.integration.test_decision_strata_draw import client as client  # the fixture
from tests.integration.test_decision_strata_draw import org as org  # the fixture

pytestmark = pytest.mark.asyncio

OP = "/v1/knowledge.suites.decision_label"
SAMPLE = "/v1/knowledge.suites.decision_sample"
MEETINGS = {**RULE, "origins": ["meeting"]}  # every meeting of the namespace, one set each
# A meeting's first turn is Ben's outcome, its second Ana's reply.
OUTCOME = [{"ref": "d1", "support": [{"turn": 1}], "owner": {"turn": 1}}]
SAME_OUTCOME = [
    {"ref": "ship", "support": [{"turn": 1, "start": 5, "end": 12}], "owner": {"turn": 1}}
]
REPLY = [{"ref": "d1", "support": [{"turn": 2}]}]


async def _post(
    client: httpx.AsyncClient, op: str, token: str, org: str, namespace: str, **body: Any
) -> httpx.Response:
    return await client.post(
        op,
        json={"org": org, "namespace": namespace, **body},
        headers={"Authorization": f"Bearer {token}"},
    )


async def _ok(
    client: httpx.AsyncClient, token: str, org: str, namespace: str, **body: Any
) -> dict[str, Any]:
    r = await _post(client, OP, token, org, namespace, **body)
    assert r.status_code == 200, r.text[:600]
    out: dict[str, Any] = r.json()
    return out


async def _drawn(
    client: httpx.AsyncClient, mint: Callable[..., str], org: str, meetings: int
) -> tuple[str, str]:
    """A namespace of `meetings` meetings with an open task holding each; its name and
    its admin's token."""
    ns, _ = await _namespace(org, meetings=meetings, threads=0)
    admin = _person(mint, org, ns)
    r = await _post(client, SAMPLE, admin, org, ns, action="draw", rule=MEETINGS)
    assert r.status_code == 200, r.text[:600]
    return ns, admin


async def _rows(org: str, namespace: str) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    got = await get_client().query_all(
        """SELECT row_kind, item_id, labeller, state, body, source_uri
        FROM loom.decision_strata FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND row_kind != 'task'
        ORDER BY row_kind, item_id, labeller""",
        {"org": org, "ns": namespace},
    )
    return [dict(r) for r in got]


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {i["item_id"]: i["state"] for i in out["items"]}


async def test_two_writers_agree_and_a_third_adjudicates_their_disagreement(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a set seats a third without a disagreement or none with one, when two
    labels of the same decision do not agree or two of different ones do, when a
    labeller sees the other's label, when a stale version overwrites a label, when the
    task's progress misses a label, or when a label row holds an item's words."""
    ns, admin = await _drawn(client, mint_test_token, org, meetings=2)
    ana, bo, cy = (_person(mint_test_token, org, ns, role="writer") for _ in range(3))

    claimed = await _ok(client, ana, org, ns, action="claim")
    assert len(claimed["items"]) == 2 and not claimed["none_left"]
    assert {(i["state"], i["turns"], i["access"]) for i in claimed["items"]} == {
        ("claimed", 2, "namespace")
    }
    first, second = sorted(_states(claimed))
    assert set(_states(await _ok(client, bo, org, ns, action="claim"))) == {first, second}
    nothing = await _ok(client, cy, org, ns, action="claim")
    assert (nothing["items"], nothing["none_left"]) == ([], True)

    out = await _ok(client, ana, org, ns, action="label", item_id=first, decisions=OUTCOME)
    (item,) = out["items"]
    assert (item["state"], item["label_version"], item["other_labels"]) == ("labelled", 1, [])
    out = await _ok(client, bo, org, ns, action="label", item_id=first, decisions=SAME_OUTCOME)
    assert (out["items"][0]["state"], out["items"][0]["label"][0]["ref"]) == ("agreed", "ship")
    await _ok(client, ana, org, ns, action="label", item_id=second, decisions=OUTCOME)
    await _ok(client, bo, org, ns, action="label", item_id=second, decisions=REPLY)
    listed = await _ok(client, ana, org, ns, action="list")
    assert _states(listed) == {first: "agreed", second: "needs_adjudication"}
    stale = await _post(client, OP, ana, org, ns, action="label", item_id=first, decisions=REPLY)
    assert stale.status_code == 409, stale.text[:400]
    assert (stale.json()["detail"]["reason"], stale.json()["detail"]["label_version"]) == (
        "stale",
        1,
    )

    third = await _ok(client, cy, org, ns, action="claim")
    assert _states(third) == {second: "needs_adjudication"}
    (seen,) = (await _ok(client, cy, org, ns, action="get", item_id=second))["items"]
    assert [labels[0]["support"] for labels in seen["other_labels"]] == [
        [{"turn": 1, "start": -1, "end": -1}],
        [{"turn": 2, "start": -1, "end": -1}],
    ]
    done = await _ok(client, cy, org, ns, action="adjudicate", item_id=second, decisions=REPLY)
    assert (done["items"][0]["state"], done["items"][0]["label_version"]) == ("adjudicated", 1)

    progress = await _post(client, SAMPLE, admin, org, ns, action="get")
    meeting = progress.json()["origins"]["meeting"]
    assert (meeting["claimed"], meeting["labelled_twice"], meeting["adjudicated"]) == (2, 2, 1)
    rows = await _rows(org, ns)
    labels = [r for r in rows if r["row_kind"] in ("label", "adjudication")]
    assert len(labels) == 5
    for r in labels:
        assert set(json.loads(r["body"])) == {"version", "decisions"}
        assert "export" not in r["body"] and "Friday" not in r["body"]


async def test_three_claims_for_the_last_seat_seat_two(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a claim does not read the set's claims again after writing its own, so
    that three writers racing for a two-seat set all hold it."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    tokens = [_person(mint_test_token, org, ns, role="writer") for _ in range(3)]
    outs = await asyncio.gather(*(_ok(client, t, org, ns, action="claim") for t in tokens))
    assert sorted(len(o["items"]) for o in outs) == [0, 1, 1]
    held = [r for r in await _rows(org, ns) if r["row_kind"] == "claim" and r["state"] == "held"]
    assert len({r["labeller"] for r in held}) == 2


async def test_words_a_service_account_and_no_open_task_are_refused(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a label stores text sent beside its references, when a credential with
    no person behind it labels, or when a namespace with no open task takes a claim."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    ana = _person(mint_test_token, org, ns, role="writer")
    (item,) = (await _ok(client, ana, org, ns, action="claim"))["items"]
    worded = [{**OUTCOME[0], "text": "We ship the export on Friday."}]
    r = await _post(
        client, OP, ana, org, ns, action="label", item_id=item["item_id"], decisions=worded
    )
    assert r.status_code == 422 and "text" in r.text, r.text[:400]

    service = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    r = await _post(client, OP, service, org, ns, action="list")
    assert (r.status_code, r.json()["detail"]["reason"]) == (403, "person_required"), r.text

    empty = f"strata-label-{uuid.uuid4().hex[:6]}"
    bo = _person(mint_test_token, org, empty, role="writer")
    none = await _ok(client, bo, org, empty, action="list")
    assert (none["task_id"], none["task_state"], none["items"]) == ("", "none", [])
    r = await _post(client, OP, bo, org, empty, action="claim")
    assert (r.status_code, r.json()["detail"]["reason"]) == (409, "task_closed"), r.text
    assert [r for r in await _rows(org, ns) if r["row_kind"] == "label"] == []


async def test_a_privacy_removal_takes_the_claims_and_labels_of_its_document(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a privacy removal of a labelled document leaves a claim or label row of
    its address, or takes another document's."""
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete
    from server.knowledge.store import document_purge
    from server.knowledge.store import documents as documents_repo

    ns, _ = await _drawn(client, mint_test_token, org, meetings=2)
    ana = _person(mint_test_token, org, ns, role="writer")
    for item in (await _ok(client, ana, org, ns, action="claim"))["items"]:
        await _ok(client, ana, org, ns, action="label", item_id=item["item_id"], decisions=OUTCOME)
    removed, kept = sorted({r["source_uri"] for r in await _rows(org, ns)})

    head = await documents_repo.get_one(org, ns, removed)
    assert head is not None
    await handle_knowledge_delete(KnowledgeDeleteInput(org=org, namespace=ns, source_uri=removed))
    removal = {
        "removed_doc_ids": {removed: [head.doc_id]},
        "removed_at": {removed: datetime.now(UTC).replace(tzinfo=None)},
    }
    result = await document_purge.purge_documents(org, ns, [removed], vectors="now", **removal)
    assert result.done == [removed]
    left = {(r["row_kind"], r["source_uri"]) for r in await _rows(org, ns)}
    assert left == {("item", kept), ("claim", kept), ("label", kept)}


async def test_knowledge_suites_decision_label_out_of_reach_answers_as_missing(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """A writer of another namespace listing, claiming or reading the sampled items of a
    namespace with an open task is refused as for a namespace that holds nothing, naming
    no task or item, and the namespace's rows stay as they were."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    ana = _person(mint_test_token, org, ns, role="writer")
    (item,) = (await _ok(client, ana, org, ns, action="claim"))["items"]
    before = await _rows(org, ns)

    other = f"strata-other-{uuid.uuid4().hex[:6]}"
    theirs_writer = _person(mint_test_token, org, other, role="writer")
    empty = f"strata-empty-{uuid.uuid4().hex[:6]}"

    def refusal(r: httpx.Response, namespace: str) -> tuple[int, str, str]:
        detail = r.json()["detail"]
        return r.status_code, detail["code"], detail["message"].replace(namespace, "<ns>")

    for body in (
        {"action": "list"},
        {"action": "claim"},
        {"action": "get", "item_id": item["item_id"]},
        {"action": "label", "item_id": item["item_id"], "decisions": OUTCOME},
    ):
        theirs = await _post(client, OP, theirs_writer, org, ns, **body)
        absent = await _post(client, OP, theirs_writer, org, empty, **body)
        assert theirs.status_code == 403, theirs.text[:400]
        assert refusal(theirs, ns) == refusal(absent, empty)
        assert item["item_id"] not in theirs.text
    assert await _rows(org, ns) == before
