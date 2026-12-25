"""Labels on an assistant answer's run, against a live server with auth on.

An answer row is seeded as a finished answer leaves it (`tests/integration/
_answer_fixtures.py`). The asker labels the run, and the label keeps the answer's hash
and namespaces read; a newer label replaces the labeler's earlier one. A caller who
neither asked the run, nor is in its audience, nor reads every namespace it read, and a
caller of another org, are answered as for a run nobody recorded. A namespace erasure
removes the answer that read the namespace with its labels and keeps an answer that did
not. The case that asks the assistant itself runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1`
states that the server answers with its offline provider.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.assistant.domain.feedback import CitedItem
from tests.integration._answer_fixtures import (
    RETENTION_DAYS,
    finished_answer,
    rows_of,
    seed_answer,
    submit_label,
)
from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._resources import auth_on, past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# The model the offline provider answers as (server/assistant/app/service.py).
OFFLINE_MODEL = "fake-echo-1"
# Longer than the longest an answer may run: the assistant refuses a token that would
# expire before its answer could.
TOKEN_TTL_S = 2 * 3600
# A judge's fingerprint (`server.observability.judge_trust.fingerprint`), '' for none.
FINGERPRINT = re.compile(r"(?:jf1:[0-9a-f]{32})?")


@dataclass
class World:
    """One org with a home namespace and a namespace the answer also read."""

    url: str
    org: str
    home: str
    read: str
    asker: str
    mint: Callable[..., str]
    client: httpx.AsyncClient

    def person(self, email: str, namespaces: list[str], role: str = "viewer", **kw: Any) -> str:
        return self.mint(
            org=kw.pop("org", self.org),
            namespaces=namespaces,
            roles=[role],
            subject=email,
            is_service_account=False,
            **kw,
        )


@pytest.fixture
async def world(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[World]:
    if not await auth_on(control_plane_url):
        pytest.skip("who may label a run is decided by the token: needs a server with auth on")
    suffix = uuid.uuid4().hex[:6]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        yield World(
            url=control_plane_url,
            org=unique_org("answer-feedback"),
            home=f"support-{suffix}",
            read=f"policies-{suffix}",
            asker=f"ada-{suffix}@example.com",
            mint=mint_test_token,
            client=client,
        )


def _missing(response: httpx.Response, run_id: str) -> tuple[int, str, str]:
    """A refusal with the run id taken out of its message."""
    detail = response.json().get("detail") or {}
    return (
        response.status_code,
        detail.get("code", ""),
        detail.get("message", "").replace(run_id, "<run>"),
    )


async def test_the_asker_labels_the_run_and_a_newer_label_replaces_the_earlier(
    world: World, ch_client: Any
) -> None:
    w = world
    cited = CitedItem("memory", w.read, "refunds/window", 3, -1, True)
    answer = finished_answer(w.org, w.home, read=[w.read], citations=[cited])
    seeded = seed_answer(ch_client, answer, asker=w.asker)
    token = w.person(w.asker, [w.home])

    first = await submit_label(w.client, token, w.org, answer.run_id, "wrong", "  Off by a week. ")
    assert first.status_code == 200, first.text[:400]
    body = first.json()
    assert (body["run_id"], body["label"], body["labeler_kind"]) == (
        answer.run_id,
        "wrong",
        "person",
    )
    assert body["recorded_at"]
    again = await submit_label(w.client, token, w.org, answer.run_id, "correct")
    assert again.status_code == 200, again.text[:400]

    async def labelled() -> list[dict[str, Any]]:
        rows = rows_of(ch_client, w.org, answer.run_id)
        return rows if [r["label"] for r in rows] == ["", "correct"] else []

    stored, label = await eventually(labelled, description="the newer label to replace")
    assert stored == {
        "kind": "answer",
        "labeler": "",
        "labeler_kind": "",
        "label": "",
        "note": "",
        "answer_sha256": answer.answer_sha256,
        "fingerprint": "",
        "namespaces_read": [w.home, w.read],
        "cited": 1,
        "audience": "",
        "namespace": w.home,
        "user_id": w.asker,
        "actor": seeded["actor"],
        "source_class": "observed",
        "retention_days": RETENTION_DAYS,
    }
    assert FINGERPRINT.fullmatch(label.pop("fingerprint"))
    assert label == {
        "kind": "label",
        "labeler": w.asker,
        "labeler_kind": "person",
        "label": "correct",
        "note": "",
        "answer_sha256": answer.answer_sha256,
        "namespaces_read": [w.home, w.read],
        "cited": 0,
        "audience": "",
        "namespace": w.home,
        "user_id": w.asker,
        "actor": seeded["actor"],
        "source_class": "asserted",
        "retention_days": RETENTION_DAYS,
    }


async def test_a_note_on_a_retraction_or_past_the_bound_is_refused(world: World) -> None:
    w = world
    token = w.person(w.asker, [w.home])
    run_id = f"assistant-{uuid.uuid4().hex}"
    retracted = await submit_label(w.client, token, w.org, run_id, "retracted", "why")
    assert retracted.status_code == 422, retracted.text[:400]
    assert retracted.json()["detail"]["reason"] == "note_on_retracted"
    long = await submit_label(w.client, token, w.org, run_id, "wrong", "x" * 8000)
    assert long.status_code == 422, long.text[:400]
    detail = long.json()["detail"]
    assert detail["reason"] == "note_too_long" and isinstance(detail["limit"], int), detail


async def test_assistant_feedback_submit_out_of_reach_answers_as_missing(
    world: World, ch_client: Any
) -> None:
    """A viewer of the home namespace who does not read the other namespace the answer
    read, and a caller of another org, are each answered as for a run nobody recorded,
    and nothing is stored; a viewer of both namespaces labels it."""
    w = world
    answer = finished_answer(w.org, w.home, read=[w.read])
    seed_answer(ch_client, answer, asker=w.asker)
    absent = f"assistant-{uuid.uuid4().hex}"

    home_only = w.person(f"bo-{uuid.uuid4().hex[:6]}@example.com", [w.home])
    theirs = await submit_label(w.client, home_only, w.org, answer.run_id, "wrong")
    nobody = await submit_label(w.client, home_only, w.org, absent, "wrong")
    assert theirs.status_code == nobody.status_code == 404, theirs.text[:400]
    assert _missing(theirs, answer.run_id) == _missing(nobody, absent)

    other = unique_org("answer-feedback-other")
    elsewhere = w.person(w.asker, [w.home], org=other)
    foreign = await submit_label(w.client, elsewhere, other, answer.run_id, "wrong")
    unknown = await submit_label(w.client, elsewhere, other, absent, "wrong")
    assert foreign.status_code == unknown.status_code == 404, foreign.text[:400]
    assert _missing(foreign, answer.run_id) == _missing(unknown, absent)
    assert [r["kind"] for r in rows_of(ch_client, w.org, answer.run_id)] == ["answer"]

    both = w.person(f"cy-{uuid.uuid4().hex[:6]}@example.com", [w.home, w.read])
    labelled = await submit_label(w.client, both, w.org, answer.run_id, "unsure")
    assert labelled.status_code == 200, labelled.text[:400]


async def test_a_namespace_erasure_removes_the_answers_that_read_it(
    world: World, ch_client: Any
) -> None:
    w = world
    reading = finished_answer(w.org, w.home, read=[w.read])
    home_only = finished_answer(w.org, w.home)
    for answer in (reading, home_only):
        seed_answer(ch_client, answer, asker=w.asker)
        r = await submit_label(w.client, w.person(w.asker, [w.home]), w.org, answer.run_id, "wrong")
        assert r.status_code == 200, r.text[:400]
    admin = w.mint(org=w.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    erased = await past_rate_limit(
        lambda: w.client.post(
            "/v1/erasure.request",
            json={
                "org": w.org,
                "scope_type": "namespace",
                "scope_value": w.read,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {admin}"},
            timeout=180.0,
        )
    )
    assert erased.status_code == 200, erased.text[:400]
    receipt = erased.json()
    assert receipt["status"] == "completed", receipt
    assert receipt["census"]["loom.answer_feedback"] == 0, receipt["census"]

    assert rows_of(ch_client, w.org, reading.run_id) == []
    assert [r["kind"] for r in rows_of(ch_client, w.org, home_only.run_id)] == ["answer", "label"]
    again = await submit_label(
        w.client, w.person(w.asker, [w.home]), w.org, reading.run_id, "correct"
    )
    assert again.status_code == 404, again.text[:400]


async def test_an_answer_the_assistant_finished_takes_its_askers_label(world: World) -> None:
    """The offline assistant's answer says its run takes a label, and the asker's label is
    stored."""
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    w = world
    viewer = w.person(w.asker, [w.home], ttl_seconds=TOKEN_TTL_S)
    admin = w.mint(org=w.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    headers = {"Authorization": f"Bearer {admin}"}
    granted = await past_rate_limit(
        lambda: w.client.post(
            "/v1/grants.create",
            json={"org": w.org, "namespace": w.home, "subject": w.asker, "role": "viewer"},
            headers=headers,
        )
    )
    assert granted.status_code == 200, granted.text[:400]
    await acl_change_adopted_async()
    asked = await past_rate_limit(
        lambda: w.client.post(
            "/v1/assistant.ask",
            json={"org": w.org, "namespace": w.home, "question": "What is the refund window?"},
            headers={"Authorization": f"Bearer {viewer}"},
            timeout=180.0,
        )
    )
    assert asked.status_code == 200, asked.text[:400]
    answer = asked.json()
    assert answer["model"] == OFFLINE_MODEL, "the server's assistant is not its offline one"
    assert answer["feedback_recorded"] is True, answer
    assert answer["feedback_note_chars"] > 0, answer
    labelled = await submit_label(w.client, viewer, w.org, answer["run_id"], "partly_correct")
    assert labelled.status_code == 200, labelled.text[:400]
