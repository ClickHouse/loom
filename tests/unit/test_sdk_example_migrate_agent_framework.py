"""sdk/python/examples/migrate_agent_framework.py runs against a scripted server: it
publishes the report twice under one idempotency key with an empty label, reads it back
and deletes it, deletes it too when a check or a call fails, and exits 1 when a check
fails. Without LOOM_NAMESPACE it registers a new namespace with no owner first, and a
refused registration ends the run.

`answer_in_conversation`, in a public conversation on a server that enforces the
audience, posts `Nothing found.` for no hit and names an untitled hit by its address alone.
A headless run logs a leg narrowed for the audience that counts no item, and refuses an
answer for the asker alone before it reads.

`answer_with_citations` links the answer's key to each cited item before it stores the
answer, links the key a merge stored the text under too, and stops on a write whose label
was not checked with its links in place."""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from loom import Agent, ValidationError

from tests.unit._migration_example import load_example

MODULE = "migrate_agent_framework_example"


class Server:
    """Loom as the example sees it: `knowledge.upsert` stores a new revision for a new
    idempotency key and answers a repeated key as it answered the first."""

    def __init__(
        self,
        *,
        ignores_key: bool = False,
        unchecked: bool = False,
        refuses: bool = False,
        refuses_register: bool = False,
    ) -> None:
        self.ignores_key = ignores_key  # stores every upsert, as if each key were new
        self.unchecked = unchecked  # stores the report without computing its label
        self.refuses = refuses  # refuses the upsert 422
        self.refuses_register = refuses_register  # refuses namespace.register 422
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []  # (op, body, key)
        self.replies: dict[str, dict[str, Any]] = {}  # idempotency key → its answer
        self.docs: dict[str, dict[str, Any]] = {}  # source_uri → content and revision
        self.deleted: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("LOOM_ORG", "LOOM_NAMESPACE", "LOOM_AUTO_RUN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("LOOM_API_KEY", "k")
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(self)),
        )

    def __call__(self, req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content or b"{}")
        key = req.headers.get("Idempotency-Key")
        self.calls.append((op, body, key))
        uri = body.get("source_uri", "")
        if op == "namespace.register":
            if self.refuses_register:
                detail = {"code": "VALIDATION_FAILED", "reason": "owner_unknown"}
                return httpx.Response(422, json={"detail": detail})
            return httpx.Response(200, json={"registered": True})
        if op == "knowledge.upsert":
            if self.refuses:
                detail = {"code": "VALIDATION_FAILED", "reason": "derivation_required"}
                return httpx.Response(422, json={"detail": detail})
            if key in self.replies and not self.ignores_key:
                return httpx.Response(200, json=self.replies[key])
            revision = self.docs.get(uri, {}).get("revision", 0) + 1
            self.docs[uri] = {"content": body["content"], "revision": revision}
            reply = {
                "source_uri": uri,
                "revision": revision,
                "label_checked": not self.unchecked,
                "input_namespaces": [],
            }
            self.replies[str(key)] = reply
            return httpx.Response(200, json=reply)
        if op == "knowledge.get":
            doc = self.docs.get(uri)
            if doc is None:
                return httpx.Response(200, json={"found": False})
            return httpx.Response(200, json={"found": True, "complete": True, **doc})
        if op == "knowledge.bulk_delete":
            self.deleted += body["source_uris"]
            for gone in body["source_uris"]:
                self.docs.pop(gone, None)
            return httpx.Response(200, json={"deleted": [], "total_chunks_tombstoned": 0})
        return httpx.Response(404, json={"detail": {"code": "NOT_FOUND"}})

    def ops(self) -> list[str]:
        return [op for op, _, _ in self.calls]


async def test_every_check_passes_and_the_report_is_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server()
    server.install(monkeypatch)
    example = load_example(MODULE)
    assert await example.main() == 0
    assert server.ops() == [
        "namespace.register",
        "knowledge.upsert",
        "knowledge.upsert",
        "knowledge.get",
        "knowledge.bulk_delete",
    ]
    register = server.calls[0][1]
    assert register["namespace"].startswith("py-example-")
    assert register["owner_email"] == "" and register["kind"] == "bench"
    first, again = (call for call in server.calls if call[0] == "knowledge.upsert")
    (uri,) = server.deleted
    # Both publishes send the same report, with an empty label, under the key of its address.
    assert first == again and first[2] == f"report:{uri}"
    assert first[1]["labels"] == [] and first[1]["content"] == example.BODY
    assert not server.docs
    out = capsys.readouterr().out
    assert f"{uri}: revision 1, {len(example.BODY)} characters" in out
    assert "all checks passed" in out


async def test_a_second_store_fails_the_run_and_the_report_is_still_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server(ignores_key=True)
    server.install(monkeypatch)
    assert await load_example(MODULE).main() == 1
    out = capsys.readouterr().out
    assert "FAIL: the second publish answered other than the first" in out
    assert "FAIL: the report was stored 2 times" in out
    assert "2 check(s) failed" in out
    assert server.deleted and not server.docs


async def test_a_report_stored_without_its_label_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server(unchecked=True)
    server.install(monkeypatch)
    assert await load_example(MODULE).main() == 1
    out = capsys.readouterr().out
    assert "FAIL: the report was not stored with an empty label" in out
    assert "1 check(s) failed" in out
    assert server.deleted and not server.docs


async def test_a_refused_publish_still_deletes_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server(refuses=True)
    server.install(monkeypatch)
    with pytest.raises(ValidationError):
        await load_example(MODULE).main()
    assert server.ops() == ["namespace.register", "knowledge.upsert", "knowledge.bulk_delete"]


async def test_a_refused_registration_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server(refuses_register=True)
    server.install(monkeypatch)
    with pytest.raises(ValidationError):
        await load_example(MODULE).main()
    assert server.ops() == ["namespace.register"]


async def test_a_namespace_loom_namespace_names_is_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server()
    server.install(monkeypatch)
    monkeypatch.setenv("LOOM_NAMESPACE", "team")
    assert await load_example(MODULE).main() == 0
    assert server.ops()[0] == "knowledge.upsert" and "namespace.register" not in server.ops()


ASKER = "user:pat@example.com"
HIT = {"namespace": "handbook", "source_uri": "docs/handbook.md", "title": "Handbook"}
LEG = {"leg": "memory", "state": "skipped", "reason": "audience"}


def _search(*hits: dict[str, Any], legs: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    """A `search.query` answer with `hits` and `legs`, counting no withheld item."""
    coverage = {"complete": not legs, "legs": list(legs), "withheld": {}}
    return {"knowledge": {"results": list(hits)}, "coverage": coverage}


@dataclass
class Chat:
    """What the example delivered to each channel, and the ops it sent."""

    posted: list[str] = field(default_factory=list)
    told: list[str] = field(default_factory=list)
    logged: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)

    async def post(self, text: str) -> None:
        self.posted.append(text)

    async def tell(self, text: str) -> None:
        self.told.append(text)


async def _answer(
    chat: Chat,
    search: dict[str, Any],
    *,
    open_principal: str | None = "everyone",
    headless: bool = False,
) -> str:
    """`answer_in_conversation` in a public conversation, on a server that enforces the
    audience and answers `search.query` with `search` and the audience the request sent."""
    example = load_example(MODULE)

    def serve(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        chat.sent.append(op)
        if op == "ops.capabilities":
            return httpx.Response(200, json={"audience": "enforced"})
        return httpx.Response(200, json={"audience": request.headers["X-Loom-Audience"], **search})

    agent = Agent("acme", "handbook", "helper", api_key="k", base_url="http://loom.test")
    agent.transport._client._transport = httpx.MockTransport(serve)
    conv = example.Conversation(
        asker=ASKER, members=(), public=True, group="group:team", open_principal=open_principal
    )
    delivery = example.Delivery(chat.post, None if headless else chat.tell, chat.logged.append)
    try:
        return str(await example.answer_in_conversation(agent, "Renewal due?", conv, delivery))
    finally:
        await agent.close()


async def test_an_answer_with_no_hit_posts_nothing_found() -> None:
    chat = Chat()
    assert await _answer(chat, _search()) == "everyone"
    assert chat.sent == ["ops.capabilities", "search.query"]
    assert (chat.posted, chat.told, chat.logged) == (["Nothing found."], [], [])


async def test_a_headless_run_logs_a_narrowed_leg_that_counts_no_item() -> None:
    chat = Chat()
    assert await _answer(chat, _search(HIT, legs=(LEG,)), headless=True) == "everyone"
    assert chat.posted == ["Handbook (docs/handbook.md)"]
    assert chat.logged == ["withheld for the audience: a leg was narrowed"]


async def test_an_answer_for_the_asker_alone_names_an_untitled_hit_by_its_address() -> None:
    chat = Chat()
    assert await _answer(chat, _search({**HIT, "title": ""}), open_principal=None) == ASKER
    assert (chat.posted, chat.told) == ([], ["docs/handbook.md"])


async def test_a_headless_answer_for_the_asker_alone_is_refused_before_the_read() -> None:
    chat = Chat()
    with pytest.raises(ValueError, match="headless"):
        await _answer(chat, _search(HIT), open_principal=None, headless=True)
    assert chat.sent == ["ops.capabilities"]
    assert (chat.posted, chat.told, chat.logged) == ([], [], [])


KEY = "answers/renewal"
HELD = "answers/renewal-date"
CITED = [("support", "threads/t-1"), ("support", "threads/t-2")]
Sent = list[tuple[str, dict[str, Any]]]


async def _cite(stored: dict[str, Any], sent: Sent) -> Any:
    """`answer_with_citations` on a server that answers `memory.set` with `stored`; each op
    it sends, with its body, goes to `sent`."""
    example = load_example(MODULE)

    def serve(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        sent.append((op, json.loads(request.content)))
        return httpx.Response(200, json=stored if op == "memory.set" else {"linked": True})

    agent = Agent("acme", "support", "answers", api_key="k", base_url="http://loom.test")
    agent.transport._client._transport = httpx.MockTransport(serve)
    try:
        return await example.answer_with_citations(
            agent, memory_key=KEY, answer="Due Friday.", cited=CITED, run_id="run-1"
        )
    finally:
        await agent.close()


def _links(sent: Sent) -> list[tuple[str, str, str]]:
    """The links sent, sorted: a key's links are sent side by side."""
    return sorted(
        (b["from_key"], b["to_key"], b["relation"]) for op, b in sent if op == "memory.link"
    )


async def test_an_answer_is_linked_to_what_it_cites_before_it_is_stored() -> None:
    stored = {"memory_key": KEY, "label_checked": True}
    sent: Sent = []
    assert await _cite(stored, sent) == stored
    assert [op for op, _ in sent] == ["memory.link", "memory.link", "memory.set"]
    assert _links(sent) == sorted((KEY, uri, "derived_from") for _, uri in CITED)
    refs = ["knowledge:support/threads/t-1", "knowledge:support/threads/t-2"]
    assert sent[-1][1]["derived_from"] == refs


async def test_an_answer_merged_into_another_key_links_that_key_too() -> None:
    sent: Sent = []
    await _cite({"memory_key": KEY, "merged_into_key": HELD, "label_checked": True}, sent)
    assert [op for op, _ in sent] == ["memory.link"] * 2 + ["memory.set"] + ["memory.link"] * 2
    assert _links(sent) == sorted((k, uri, "derived_from") for k in (KEY, HELD) for _, uri in CITED)


async def test_an_unchecked_answer_is_refused_with_its_links_in_place() -> None:
    stored = {"merged_into_key": HELD, "label_checked": False, "label_unchecked_reason": "x"}
    sent: Sent = []
    with pytest.raises(RuntimeError, match="unlabelled write: x"):
        await _cite(stored, sent)
    assert {key for key, _, _ in _links(sent)} == {KEY, HELD}
