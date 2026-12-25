"""Labels on an assistant answer's run, against a live server with auth on.

An answer row is seeded as a finished answer leaves it (`tests/integration/
_answer_fixtures.py`). The asker labels the run, and the label keeps the answer's hash
and namespaces read; a newer label replaces the labeler's earlier one. A caller who
neither asked the run, nor is in its audience, nor reads every namespace it read, and a
caller of another org, are answered as for a run nobody recorded. A namespace erasure
removes the answer that read the namespace with its labels and keeps an answer that did
not. The case that asks the assistant itself runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1`
states that the server answers with its offline provider.

An admin of the home namespace lists its labelled answers: each with the label it counts,
a note only for an admin who reads every namespace the answer read (an audience the token
is bound to narrows that too), and cited items only in namespaces the admin reads.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.assistant.domain.feedback import CitedItem, LabelRow, effective_label
from tests.integration._answer_fixtures import (
    RETENTION_DAYS,
    answer_row_of,
    finished_answer,
    label_of,
    list_answers,
    rows_of,
    seed_answer,
    seed_rows,
    submit_label,
)
from tests.integration._audience_world import audience_world, person_token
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


NOTE = "The refund window is 14 days for annual plans."


def _email(name: str) -> str:
    return f"{name}-{uuid.uuid4().hex[:6]}@example.com"


async def _listed(
    w: World, token: str, run_id: str, namespace: str = "", **body: Any
) -> dict[str, Any]:
    """The listed item of `run_id`, once the list holds it."""

    async def item() -> dict[str, Any] | None:
        r = await list_answers(w.client, token, w.org, namespace or w.home, **body)
        assert r.status_code == 200, r.text[:400]
        return next((i for i in r.json()["items"] if i["run_id"] == run_id), None)

    return await eventually(item, description="the labelled answer to be listed")


def _label_rows(item: dict[str, Any]) -> list[LabelRow]:
    """A listed item's labels as the domain reads them; the list orders a tie by version."""
    return [
        LabelRow(
            kind="judge" if lb["labeler_kind"] == "judge" else "label",
            labeler=lb["labeler"],
            labeler_kind=lb["labeler_kind"],
            label=lb["label"],
            note=lb["note"],
            closed=lb["closed"],
            version=0,
            recorded_at=datetime.fromisoformat(lb["recorded_at"]),
            fingerprint=lb["fingerprint"],
        )
        for lb in item["labels"]
    ]


async def test_a_note_shows_only_to_an_admin_who_reads_every_namespace_the_answer_read(
    world: World, ch_client: Any
) -> None:
    """An admin of the home namespace who reads the other namespace sees the note and both
    cited items; one who does not sees the label with its note withheld, the home item,
    one hidden item and no name of the other namespace."""
    w = world
    cited = [
        CitedItem("document", w.home, "kb://acme/refunds.md", 4, -1, True),
        CitedItem("document", w.read, "kb://acme/annual-plans.md", 2, -1, True),
    ]
    answer = finished_answer(w.org, w.home, read=[w.read], citations=cited)
    seed_answer(ch_client, answer, asker=w.asker)
    sent = await submit_label(
        w.client, w.person(w.asker, [w.home]), w.org, answer.run_id, "wrong", NOTE
    )
    assert sent.status_code == 200, sent.text[:400]

    reads_both = w.person(_email("a1"), [w.home, w.read], role="admin")
    seen = await _listed(w, reads_both, answer.run_id, include_notes=True)
    [label] = seen["labels"]
    assert (label["label"], label["labeler"], label["note"], label["note_withheld"]) == (
        "wrong",
        w.asker,
        NOTE,
        False,
    )
    assert [(c["namespace"], c["key"], c["version"]) for c in seen["cited_items"]] == [
        (w.home, "kb://acme/refunds.md", 4),
        (w.read, "kb://acme/annual-plans.md", 2),
    ]
    assert (seen["cited_hidden"], seen["namespaces_read_count"]) == (0, 2)

    home_only = w.person(_email("a2"), [w.home], role="admin")
    r = await list_answers(
        w.client, home_only, w.org, w.home, run_id=answer.run_id, include_notes=True
    )
    assert r.status_code == 200, r.text[:400]
    [item] = r.json()["items"]
    [label] = item["labels"]
    assert (label["label"], label["note"], label["note_withheld"]) == ("wrong", "", True)
    assert [c["namespace"] for c in item["cited_items"]] == [w.home]
    assert (item["cited_hidden"], item["namespaces_read_count"]) == (1, 2)
    assert w.read not in r.text and NOTE not in r.text


async def test_a_persons_label_counts_over_automation_and_the_judge(
    world: World, ch_client: Any
) -> None:
    w = world
    answer = finished_answer(w.org, w.home, read=[w.read])
    row = seed_answer(ch_client, answer, asker=w.asker)
    person = await submit_label(
        w.client, w.person(w.asker, [w.home]), w.org, answer.run_id, "correct"
    )
    assert person.status_code == 200, person.text[:400]
    bot = w.mint(org=w.org, namespaces=[w.home, w.read], roles=["viewer"], subject="triage-bot")
    automation = await submit_label(w.client, bot, w.org, answer.run_id, "wrong")
    assert automation.status_code == 200, automation.text[:400]
    assert automation.json()["labeler_kind"] == "automation"
    seed_rows(ch_client, [label_of(row, "judge:jf1:" + "c" * 32, "wrong", labeler_kind="judge")])

    admin = w.person(_email("admin"), [w.home], role="admin")

    async def all_three() -> dict[str, Any] | None:
        item = await _listed(w, admin, answer.run_id)
        return item if len(item["labels"]) == 3 else None

    item = await eventually(all_three, description="the three labels to be listed")
    assert item["effective"] == {"label": "correct", "labeler_kind": "person"}
    assert sorted(lb["labeler_kind"] for lb in item["labels"]) == [
        "automation",
        "judge",
        "person",
    ]
    wrong = await list_answers(w.client, admin, w.org, w.home, labels=["wrong"])
    assert wrong.status_code == 200, wrong.text[:400]
    assert answer.run_id not in {i["run_id"] for i in wrong.json()["items"]}


# Labels of one run, each (labeler, kind, label), in the order they were stored.
_MIXES: list[list[tuple[str, str, str]]] = [
    [("ada", "person", "correct"), ("bot", "automation", "wrong"), ("judge", "judge", "wrong")],
    [("ada", "person", "correct"), ("bo", "person", "wrong")],
    [("bot", "automation", "partly_correct"), ("ada", "person", "retracted")],
    [("judge", "judge", "unsure")],
    [("bot", "automation", "wrong"), ("judge", "judge", "correct")],
]


async def test_every_listed_answer_counts_the_label_the_domain_counts(
    world: World, ch_client: Any
) -> None:
    w = world
    answers, labels = [], []
    for i in range(20):
        answer = finished_answer(w.org, w.home)
        row = answer_row_of(answer, asker=w.asker, ago=timedelta(minutes=i))
        answers.append(row)
        labels += [
            label_of(row, name, label, labeler_kind=kind, after=timedelta(seconds=j + 1))
            for j, (name, kind, label) in enumerate(_MIXES[i % len(_MIXES)])
        ]
    seed_rows(ch_client, answers)
    seed_rows(ch_client, labels)
    admin = w.person(_email("admin"), [w.home], role="admin")

    async def every_run() -> list[dict[str, Any]]:
        r = await list_answers(w.client, admin, w.org, w.home)
        assert r.status_code == 200, r.text[:400]
        return r.json()["items"] if len(r.json()["items"]) == 20 else []

    for item in await eventually(every_run, description="the twenty runs to be listed"):
        effective = effective_label(_label_rows(item))
        assert effective is not None, item
        assert item["effective"] == {
            "label": effective.label,
            "labeler_kind": effective.labeler_kind,
        }


async def test_only_an_admin_of_the_namespace_lists_it(world: World, ch_client: Any) -> None:
    w = world
    answer = finished_answer(w.org, w.home)
    seed_rows(
        ch_client, [label_of(seed_answer(ch_client, answer, asker=w.asker), w.asker, "wrong")]
    )
    viewer = await list_answers(w.client, w.person(_email("viewer"), [w.home]), w.org, w.home)
    assert viewer.status_code == 403, viewer.text[:400]
    other = unique_org("answer-feedback-other")
    foreign = w.person(_email("admin"), [w.home], role="admin", org=other)
    elsewhere = await list_answers(w.client, foreign, w.org, w.home)
    assert elsewhere.status_code == 403, elsewhere.text[:400]
    assert answer.run_id not in viewer.text + elsewhere.text


async def test_a_long_list_pages_without_a_repeat(world: World, ch_client: Any) -> None:
    w = world
    answers = [
        answer_row_of(finished_answer(w.org, w.home), asker=w.asker, ago=timedelta(seconds=i))
        for i in range(120)
    ]
    seed_rows(ch_client, answers)
    seed_rows(ch_client, [label_of(row, w.asker, "unsure") for row in answers])
    admin = w.person(_email("admin"), [w.home], role="admin")

    async def pages() -> list[list[str]]:
        out, cursor = [], ""
        while True:
            r = await list_answers(w.client, admin, w.org, w.home, limit=50, cursor=cursor)
            assert r.status_code == 200, r.text[:400]
            out.append([i["run_id"] for i in r.json()["items"]])
            cursor = r.json()["next_cursor"]
            if not cursor:
                return out if sum(map(len, out)) == 120 else []

    got = await eventually(pages, description="the 120 runs to be listed")
    assert [len(p) for p in got] == [50, 50, 20]
    assert [run for p in got for run in p] == [row["run_id"] for row in answers]


async def test_an_older_answer_is_found_by_its_run_alone(world: World, ch_client: Any) -> None:
    """A run answered 40 days ago is past the default window and inside the retention: the
    list leaves it out, and a list of its run id finds it."""
    w = world
    answer = finished_answer(w.org, w.home)
    row = seed_answer(ch_client, answer, asker=w.asker, ago=timedelta(days=40))
    seed_rows(ch_client, [label_of(row, w.asker, "wrong")])
    admin = w.person(_email("admin"), [w.home], role="admin")
    found = await _listed(w, admin, answer.run_id, run_id=answer.run_id)
    assert found["effective"] == {"label": "wrong", "labeler_kind": "person"}
    default = await list_answers(w.client, admin, w.org, w.home)
    assert default.status_code == 200, default.text[:400]
    assert answer.run_id not in {i["run_id"] for i in default.json()["items"]}


async def test_an_audience_the_token_is_bound_to_withholds_a_note_it_cannot_read(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """The collections' maker administers P, which everyone reads, and reads S, which no
    one else reads. On an answer of P that read S, her own token sees the note; her token
    bound to the audience everyone sees it withheld."""
    if not await auth_on(control_plane_url):
        pytest.skip("an audience narrows a token's reads: needs a server with auth on")
    a = audience_world(control_plane_url, mint_test_token, ch_client)
    answer = finished_answer(a.org, a.p, read=[a.s])
    row = seed_answer(ch_client, answer, asker=_email("asker"))
    seed_rows(ch_client, [label_of(row, row["user_id"], "wrong", note=NOTE)])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        w = World(control_plane_url, a.org, a.p, a.s, "", mint_test_token, client)
        own = await _listed(w, a.token, answer.run_id, run_id=answer.run_id, include_notes=True)
        assert (own["labels"][0]["note"], own["labels"][0]["note_withheld"]) == (NOTE, False)
        bound = person_token(mint_test_token, a.org, aud_principal="everyone")
        narrowed = await _listed(w, bound, answer.run_id, run_id=answer.run_id, include_notes=True)
    assert narrowed["labels"][0]["label"] == "wrong"
    assert (narrowed["labels"][0]["note"], narrowed["labels"][0]["note_withheld"]) == ("", True)


async def test_assistant_feedback_list_out_of_reach_answers_as_missing(
    world: World, ch_client: Any
) -> None:
    """An admin of another namespace listing the home namespace is refused as for a
    namespace that holds no answer, and the refusal names no run; the home namespace's
    admin lists it."""
    w = world
    answer = finished_answer(w.org, w.home)
    seed_rows(
        ch_client, [label_of(seed_answer(ch_client, answer, asker=w.asker), w.asker, "wrong")]
    )
    theirs_admin = w.person(_email("b-admin"), [w.read], role="admin")
    theirs = await list_answers(w.client, theirs_admin, w.org, w.home)
    empty = f"empty-{uuid.uuid4().hex[:6]}"
    absent = await list_answers(w.client, theirs_admin, w.org, empty)
    assert theirs.status_code == absent.status_code == 403, theirs.text[:400]

    def refusal(r: httpx.Response, namespace: str) -> tuple[str, str]:
        detail = r.json()["detail"]
        return detail["code"], detail["message"].replace(namespace, "<ns>")

    assert refusal(theirs, w.home) == refusal(absent, empty)
    assert answer.run_id not in theirs.text
    own = w.person(_email("admin"), [w.home], role="admin")
    assert (await _listed(w, own, answer.run_id))["effective"]["label"] == "wrong"
