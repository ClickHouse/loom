"""A person's label on an assistant answer credits the documents it cited, against a live
server with auth on.

An answer row is seeded as a finished answer leaves it (`tests/integration/
_answer_fixtures.py`), citing documents written over HTTP. A person's `correct` credits
each cited document the person reads now and a read still finds, against the answer's
run and under the person; `wrong` credits nothing. Once a namespace the answer read is
erased, the answer is gone and a label of its run answers as missing, crediting nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.assistant.domain.feedback import CitedItem
from tests.integration import _erasure_counts as erasure_counts
from tests.integration._answer_fixtures import finished_answer, seed_answer, submit_label
from tests.integration._eventually import eventually
from tests.integration._resources import auth_on, past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio


@dataclass
class World:
    """One org with a home namespace and a namespace the answer also read, each holding a
    document the answer cites."""

    org: str
    home: str
    read: str
    asker: str
    mint: Callable[..., str]
    client: httpx.AsyncClient

    def person(self, email: str, namespaces: list[str], role: str = "viewer") -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=[role],
            subject=email,
            is_service_account=False,
        )

    async def call(self, op: str, body: dict[str, Any], token: str = "") -> httpx.Response:
        token = token or self.mint(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        )
        return await past_rate_limit(
            lambda: self.client.post(
                f"/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=180.0,
            )
        )

    async def document(self, namespace: str) -> CitedItem:
        """A document written in `namespace`, as an answer cites its first revision."""
        uri = f"policies/{uuid.uuid4().hex[:8]}.md"
        body = {"namespace": namespace, "source_uri": uri, "content": "Refunds: 30 days."}
        r = await self.call("knowledge.add", body)
        assert r.status_code == 200, r.text[:400]
        return CitedItem("document", namespace, uri, 1, -1, True)

    async def erased(self, namespace: str) -> dict[str, Any]:
        """The receipt of the namespace's erasure, sent again while a step left rows."""
        body = {"scope_type": "namespace", "scope_value": namespace, "requester": "ops@example.com"}
        receipt: dict[str, Any] = {}
        for _ in range(3):
            r = await self.call("erasure.request", body)
            assert r.status_code == 200, r.text[:400]
            receipt = r.json()
            if receipt["status"] == "completed":
                break
        assert receipt["status"] == "completed", receipt
        return receipt


@pytest.fixture
async def world(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[World]:
    if not await auth_on(control_plane_url):
        pytest.skip("who may label a run is decided by the token: needs a server with auth on")
    suffix = uuid.uuid4().hex[:6]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        yield World(
            org=unique_org("answer-credits"),
            home=f"support-{suffix}",
            read=f"policies-{suffix}",
            asker=f"ada-{suffix}@example.com",
            mint=mint_test_token,
            client=client,
        )


def _credits(ch_client: Any, org: str, run_id: str) -> list[tuple[Any, ...]]:
    """The run's credits as (basis, namespace, item_key, user_id, user_bound, actor)."""
    return sorted(
        ch_client.query(
            "SELECT basis, namespace, item_key, user_id, user_bound, actor"
            " FROM loom.citation_credits WHERE org = {org:String} AND run_id = {run:String}",
            parameters={"org": org, "run": run_id},
        ).result_rows
    )


async def test_the_askers_correct_credits_only_what_they_read_now(
    world: World, ch_client: Any
) -> None:
    """The asker labels without reading every namespace the answer read: their `correct`
    credits the home document and not the one in the namespace they do not read; a
    `wrong` before it credited nothing."""
    w = world
    home_doc, read_doc = await w.document(w.home), await w.document(w.read)
    answer = finished_answer(w.org, w.home, read=[w.read], citations=[home_doc, read_doc])
    seed_answer(ch_client, answer, asker=w.asker)
    asker = w.person(w.asker, [w.home])

    wrong = await submit_label(w.client, asker, w.org, answer.run_id, "wrong")
    assert wrong.status_code == 200, wrong.text[:400]
    correct = await submit_label(w.client, asker, w.org, answer.run_id, "correct")
    assert correct.status_code == 200, correct.text[:400]
    assert "credit" not in correct.text
    expected = [
        ("person_label", w.home, home_doc.item_key, w.asker, 1, f"human:{w.asker}"),
    ]

    async def credited() -> bool:
        return _credits(ch_client, w.org, answer.run_id) == expected

    await eventually(credited, description="the asker's credit")


async def test_a_deleted_document_takes_no_credit(world: World, ch_client: Any) -> None:
    w = world
    gone, kept = await w.document(w.home), await w.document(w.read)
    answer = finished_answer(w.org, w.home, read=[w.read], citations=[gone, kept])
    seed_answer(ch_client, answer, asker=w.asker)
    deleted = await w.call("knowledge.delete", {"namespace": w.home, "source_uri": gone.item_key})
    assert deleted.status_code == 200, deleted.text[:400]
    reader = w.person(f"bo-{uuid.uuid4().hex[:6]}@example.com", [w.home, w.read])
    r = await submit_label(w.client, reader, w.org, answer.run_id, "partly_correct")
    assert r.status_code == 200, r.text[:400]

    async def credited() -> list[tuple[Any, ...]]:
        return _credits(ch_client, w.org, answer.run_id)

    [credit] = await eventually(credited, description="the reader's credit")
    assert credit[:3] == ("person_label", w.read, kept.item_key)


async def test_after_an_erasure_a_label_of_the_run_answers_as_missing_and_credits_nothing(
    world: World, ch_client: Any
) -> None:
    w = world
    home_doc, read_doc = await w.document(w.home), await w.document(w.read)
    answer = finished_answer(w.org, w.home, read=[w.read], citations=[home_doc, read_doc])
    seed_answer(ch_client, answer, asker=w.asker)
    receipt = await w.erased(w.read)
    # The receipt withholds its counts from its signed-in caller; the ledger row keeps them.
    erasure_counts.withheld(receipt)
    census = erasure_counts.ledger_census(ch_client, receipt["erasure_id"])
    assert (census["loom.citation_credits"], census["loom.answer_feedback"]) == (0, 0), census
    asker = w.person(w.asker, [w.home])
    r = await submit_label(w.client, asker, w.org, answer.run_id, "correct")
    assert r.status_code == 404, r.text[:400]
    # A later credit of another run lands, so this run's would have by now.
    other = finished_answer(w.org, w.home, citations=[home_doc])
    seed_answer(ch_client, other, asker=w.asker)
    landed = await submit_label(w.client, asker, w.org, other.run_id, "correct")
    assert landed.status_code == 200, landed.text[:400]

    async def credited() -> list[tuple[Any, ...]]:
        return _credits(ch_client, w.org, other.run_id)

    await eventually(credited, description="the other run's credit")
    assert _credits(ch_client, w.org, answer.run_id) == []
