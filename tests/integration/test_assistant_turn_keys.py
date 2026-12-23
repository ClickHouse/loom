"""A turn key against a live server: while an answer with a key runs, and for the
setting's window after it completes, a request with the same key from the same caller is
refused with a 409 that names the first answer's run id, on the chat route, on
`assistant.ask` and through the Python SDK, and spends nothing. A whole answer's key is
refused the same way once its response was delivered. Another caller's same key runs,
and a key out of shape is the caller's 422.

The answers run only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that the server's
assistant answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_options.py` runs.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from loom import Agent, AnswerAlreadyStarted

from tests.integration._cost_calls import window
from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ROUTE = "/v1/assistant/chat/completions"
OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# Longer than the longest an answer may run: the assistant refuses a token that would
# expire before its answer could.
TOKEN_TTL_S = 2 * 3600
QUESTION = [{"role": "user", "content": "What changed this week?"}]


def _offline_only() -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )


class _Askers:
    """Two viewers of a fresh namespace, each granted it, who ask the assistant."""

    SUBJECTS = ("viewer", "viewer-2")

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Callable[..., str]) -> None:
        self.client = client
        self.org, self.ns = unique_org("asst-turns"), f"notes-{uuid.uuid4().hex[:6]}"
        self.tokens = {
            subject: mint_test_token(
                org=self.org,
                namespaces=[self.ns],
                roles=["viewer"],
                subject=subject,
                ttl_seconds=TOKEN_TTL_S,
            )
            for subject in self.SUBJECTS
        }
        self.admin = mint_test_token(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        )

    async def granted(self) -> None:
        """An answer reads under a token delegated from its asker's, which is capped by the
        asker's grant on the namespace."""
        for subject in self.SUBJECTS:
            body = {"org": self.org, "namespace": self.ns, "subject": subject, "role": "viewer"}
            granted = await past_rate_limit(
                lambda body=body: self.client.post(
                    "/v1/grants.create",
                    json=body,
                    headers={"Authorization": f"Bearer {self.admin}"},
                )
            )
            assert granted.status_code == 200, granted.text
        await acl_change_adopted_async()

    def request(self, turn_key: str, *, streamed: bool, subject: str = "viewer") -> dict[str, Any]:
        return {
            "json": {"messages": QUESTION, "stream": streamed, "loom": {"turn_key": turn_key}},
            "headers": {
                "Authorization": f"Bearer {self.tokens[subject]}",
                "X-Loom-Namespace": self.ns,
            },
        }

    async def whole(self, turn_key: str, *, subject: str = "viewer") -> httpx.Response:
        sent = self.request(turn_key, streamed=False, subject=subject)
        return await past_rate_limit(lambda: self.client.post(ROUTE, **sent))

    async def op(self, turn_key: str, *, subject: str = "viewer") -> httpx.Response:
        """The question through `assistant.ask`, whose input takes the key as a field."""
        body = {
            "org": self.org,
            "namespace": self.ns,
            "question": QUESTION[0]["content"],
            "turn_key": turn_key,
        }
        headers = {"Authorization": f"Bearer {self.tokens[subject]}"}
        return await past_rate_limit(
            lambda: self.client.post("/v1/assistant.ask", json=body, headers=headers)
        )

    async def answer_rows(self, *, ran: set[str], refused: int) -> dict[str, dict[str, Any]]:
        """The namespace's `assistant.ask` ledger rows by run id, once the answers `ran`
        and at least `refused` refused requests landed: each answer's row under its run
        id, and every refused request's under '', since it ran no answer."""
        start, end = window()
        body = {
            "org": self.org,
            "namespace": self.ns,
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "group_by": ["run_id"],
            "operation": "assistant.ask",
        }

        async def landed() -> dict[str, dict[str, Any]] | None:
            r = await past_rate_limit(
                lambda: self.client.post(
                    "/v1/cost.summary", json=body, headers={"Authorization": f"Bearer {self.admin}"}
                )
            )
            assert r.status_code == 200, r.text
            rows = {row["run_id"]: row for row in r.json()["rows"]}
            arrived = ran <= rows.keys() and rows.get("", {}).get("ops", 0) >= refused
            return rows if arrived else None

        return await eventually(landed, max_wait=30.0, description="the answers' ledger rows")


def _refused(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    assert not response.headers["content-type"].startswith("text/event-stream")
    detail = response.json()["detail"]
    assert (detail["code"], detail["outcome"]) == ("ANSWER_ALREADY_STARTED", "duplicate")
    return detail


async def _completed(repeat: Callable[[], Awaitable[httpx.Response]], run_id: str) -> int:
    """Send `repeat` until it is refused `completed` with `run_id`, and how many were sent.
    A whole answer's marker is written once its response ended, which may be after the
    client read it, so a repeat sent at once can still meet the answer's key held: refused
    `running`, with the same run id."""
    sent = 0

    async def refused_completed() -> bool:
        nonlocal sent
        sent += 1
        detail = _refused(await repeat())
        assert detail["run_id"] == run_id and detail["reason"] in ("running", "completed")
        return detail["reason"] == "completed"

    await eventually(refused_completed, max_wait=30.0, description="a repeat refused completed")
    return sent


async def test_a_turn_key_runs_one_answer_and_refuses_its_repeats(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _offline_only()
    key = f"turn-{uuid.uuid4().hex}"

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        askers = _Askers(client, mint_test_token)
        await askers.granted()

        async with client.stream("POST", ROUTE, **askers.request(key, streamed=True)) as first:
            assert first.status_code == 200, await first.aread()
            frames = first.aiter_lines()
            run_id = ""
            async for line in frames:
                if line.startswith("data:"):
                    run_id = json.loads(line[5:])["id"]
                    break
            assert run_id
            # The offline provider may finish before the repeat arrives.
            during = _refused(await askers.whole(key))
            assert during["reason"] in ("running", "completed")
            assert during["run_id"] == run_id
            rest = [line[5:].strip() async for line in frames if line.startswith("data:")]
        assert rest[-1] == "[DONE]", f"the stream did not end: {rest[-3:]}"
        done = json.loads(rest[-2])
        assert done["object"] == "loom.done"
        assert done["completion"]["turn_key_checked"] is True

        after = _refused(await askers.whole(key))
        assert (after["reason"], after["run_id"]) == ("completed", run_id)

        async with Agent(
            org=askers.org,
            namespace=askers.ns,
            agent="asker",
            base_url=control_plane_url,
            api_key=askers.tokens["viewer"],
        ) as agent:
            with pytest.raises(AnswerAlreadyStarted) as raised:
                await agent.assistant.ask(QUESTION[0]["content"], turn_key=key)
        assert (raised.value.reason, raised.value.run_id) == ("completed", run_id)

        # The op refuses the chat route's answer as the chat route does.
        op = _refused(await askers.op(key))
        assert (op["reason"], op["run_id"]) == ("completed", run_id)

        other = await askers.whole(key, subject="viewer-2")
        assert other.status_code == 200, other.text
        other_id = other.json()["id"]
        assert other_id != run_id
        assert other.json()["completion"]["turn_key_checked"] is True
        # A whole answer's marker is written once its response was delivered.
        again = await _completed(lambda: askers.whole(key, subject="viewer-2"), other_id)

        # Two answers ran, one per caller; the refused requests called no model.
        rows = await askers.answer_rows(ran={run_id, other_id}, refused=4 + again)
    assert rows.keys() == {run_id, other_id, ""}
    assert rows[run_id]["ops"] == rows[other_id]["ops"] == 1
    refusals = rows[""]
    assert refusals["errors"] == refusals["ops"]
    assert (refusals["tokens"], refusals["cost_usd"]) == (0, 0.0)


async def test_a_whole_answer_through_the_op_refuses_its_repeats(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`assistant.ask`'s whole answer writes its marker once its response was delivered:
    the op's repeats meet the answer running until then, and completed after, as a repeat
    on the chat route does."""
    _offline_only()
    key = f"turn-{uuid.uuid4().hex}"

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        askers = _Askers(client, mint_test_token)
        await askers.granted()
        first = await askers.op(key)
        assert first.status_code == 200, first.text
        run_id = first.json()["run_id"]
        assert run_id and first.json()["completion"]["turn_key_checked"] is True
        await _completed(lambda: askers.op(key), run_id)
        repeat = _refused(await askers.whole(key))
    assert (repeat["reason"], repeat["run_id"]) == ("completed", run_id)


async def test_a_turn_key_out_of_shape_is_the_callers_422(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _offline_only()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        askers = _Askers(client, mint_test_token)
        await askers.granted()
        refused = await askers.whole("a b")
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "turn_key_invalid")
