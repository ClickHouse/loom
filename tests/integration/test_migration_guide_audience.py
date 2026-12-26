"""The audience example of docs/guides/migrate-agent-framework.md (`answer_in_conversation`)
run as shipped, by a bot of `conversation_world` on the server in this process.

A private conversation whose members are all in the bot's group is answered under the
group: the post holds the hits the group may read and nothing of what it left out, and the
asker alone is told something was left out, or the run logs the count when headless. A
member outside the group, a failed membership check or a public conversation is answered
under the open principal, and with no open principal the asker alone gets the answer. A
server that does not enforce the audience holds the post, and a server that does is asked
once. The asker's own search finds the document the post leaves out, so the post lacks it
because of its audience.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from loom import Agent
from loom.audience import WITHHELD_FOR_AUDIENCE

from server.core.errors import BackendUnavailableError
from tests.integration import _in_process
from tests.integration._document_search import post_op
from tests.integration._migration_guide import (
    PHRASE,
    ConversationWorld,
    Refusing,
    Spy,
    conversation_world,
)
from tests.unit._migration_example import load_example

pytestmark = pytest.mark.slow


example = load_example("migrate_agent_framework_audience")


@pytest.fixture(autouse=True)
def _capabilities_unread() -> Iterator[None]:
    """Each case starts with the capabilities read its order names."""
    example._ENFORCED.clear()
    yield
    example._ENFORCED.clear()


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConversationWorld]:
    async with _in_process.served(monkeypatch) as client:
        yield await conversation_world(client)


@dataclass
class Sink:
    """A delivery that keeps what it was given: the shared post, the asker's messages and
    the run log."""

    posts: list[str] = field(default_factory=list)
    told: list[str] = field(default_factory=list)
    logged: list[str] = field(default_factory=list)

    def delivery(self, *, headless: bool = False) -> Any:
        async def post(text: str) -> None:
            self.posts.append(text)

        async def tell(text: str) -> None:
            self.told.append(text)

        return example.Delivery(post, None if headless else tell, self.logged.append)


def _agent(world: ConversationWorld, spy: Spy) -> Agent:
    # Its home namespace is one every audience reads: a read is addressed to it.
    agent = Agent(
        world.org,
        world.handbook,
        "helper",
        api_key=world.bot_token,
        base_url=_in_process.SERVED_URL,
        auto_run=False,
    )
    agent.transport._client._transport = spy
    return agent


def _conversation(
    world: ConversationWorld,
    *members: str,
    public: bool = False,
    open_principal: str | None = "everyone",
) -> Any:
    return example.Conversation(
        asker=f"user:{world.asker}",
        members=(world.asker, *members),
        public=public,
        group=world.group,
        open_principal=open_principal,
    )


async def _answer(
    world: ConversationWorld, conv: Any, sink: Sink, spy: Spy, *, headless: bool = False
) -> str:
    async with _agent(world, spy) as agent:
        audience: str = await example.answer_in_conversation(
            agent, PHRASE, conv, sink.delivery(headless=headless)
        )
    return audience


def _search_answer(spy: Spy) -> dict[str, Any]:
    [answer] = spy.answers["search.query"]
    assert isinstance(answer, dict)
    return answer


def _holds_nothing_withheld(world: ConversationWorld, post: str, answer: dict[str, Any]) -> None:
    """The post names nothing the audience left out and states nothing of it."""
    coverage = answer["coverage"]
    counts = {str(n) for n in coverage["withheld"].values()}
    left_out = (world.title("restricted"), world.uri("restricted"), world.restricted)
    assert not [text for text in left_out if text in post], post
    assert "withheld" not in post.lower()
    assert not counts & set(re.findall(r"\d+", post)), post
    assert coverage["summary"] not in post


async def test_a_group_conversation_withholds_the_restricted_match_from_the_post(
    world: ConversationWorld,
) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    audience = await _answer(world, _conversation(world, world.teammate), sink, spy)
    assert audience == world.group
    [post] = sink.posts
    assert world.title("shared") in post and world.uri("shared") in post
    answer = _search_answer(spy)
    assert answer["coverage"]["withheld"] == {"audience": 1}, answer["coverage"]
    _holds_nothing_withheld(world, post, answer)
    assert (sink.told, sink.logged) == ([WITHHELD_FOR_AUDIENCE], [])
    # The asker's own search finds the document the post left out.
    own = await post_op(
        world.client,
        "search.query",
        {
            "org": world.org,
            "namespace": world.shared,
            "query": PHRASE,
            "namespace_scope": "all_mine",
        },
        world.asker_token,
    )
    assert world.uri("restricted") in {hit["source_uri"] for hit in own["knowledge"]["results"]}


async def test_a_headless_run_logs_the_count_only(world: ConversationWorld) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    conv = _conversation(world, world.teammate)
    assert await _answer(world, conv, sink, spy, headless=True) == world.group
    assert sink.logged == ["withheld for the audience: 1"]
    [post] = sink.posts
    _holds_nothing_withheld(world, post, _search_answer(spy))
    assert sink.told == []


async def test_a_member_outside_the_group_reads_under_the_open_principal(
    world: ConversationWorld,
) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    assert await _answer(world, _conversation(world, world.outsider), sink, spy) == "everyone"
    assert spy.ops() == ["ops.capabilities", "identity.members_in", "search.query"]
    [(_, sent)] = [call for call in spy.calls if call[0] == "search.query"]
    assert sent["X-Loom-Audience"] == "everyone"
    assert _search_answer(spy)["audience"] == "everyone"
    assert sink.posts == [f"{world.title('handbook')} ({world.uri('handbook')})"]
    assert sink.told == [WITHHELD_FOR_AUDIENCE]


async def test_a_public_conversation_reads_under_the_open_principal_with_no_check(
    world: ConversationWorld,
) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    conv = _conversation(world, world.teammate, public=True)
    assert await _answer(world, conv, sink, spy) == "everyone"
    assert "identity.members_in" not in spy.ops()
    assert _search_answer(spy)["audience"] == "everyone"
    assert sink.posts == [f"{world.title('handbook')} ({world.uri('handbook')})"]


async def test_a_failed_membership_check_reads_under_the_open_principal(
    world: ConversationWorld,
) -> None:
    unreadable = BackendUnavailableError(
        "membership could not be read; retry", reason="membership_unreadable", retry_after_s=0
    )
    fault = Refusing(world.client._transport, "identity.members_in", unreadable, times=None)
    sink, spy = Sink(), Spy(fault)
    assert await _answer(world, _conversation(world, world.teammate), sink, spy) == "everyone"
    assert fault.attempts and fault.refused == len(fault.attempts)
    [(_, sent)] = [call for call in spy.calls if call[0] == "search.query"]
    assert sent["X-Loom-Audience"] == "everyone"
    assert sink.posts == [f"{world.title('handbook')} ({world.uri('handbook')})"]
    assert sink.told == [WITHHELD_FOR_AUDIENCE]


async def test_with_no_open_principal_the_asker_alone_gets_the_answer(
    world: ConversationWorld,
) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    conv = _conversation(world, world.outsider, open_principal=None)
    assert await _answer(world, conv, sink, spy) == conv.asker
    assert sink.posts == []
    # Read for the asker: what both the bot and the asker read.
    [(_, sent)] = [call for call in spy.calls if call[0] == "search.query"]
    assert sent["X-Loom-Audience"] == conv.asker
    [told] = sink.told
    assert world.uri("shared") in told and world.uri("handbook") in told, told


async def test_an_older_replica_holds_posting(world: ConversationWorld) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    spy.rewrites["ops.capabilities"] = lambda caps: {**caps, "audience": "pending"}
    conv = _conversation(world, world.teammate)
    for _ in range(2):
        with pytest.raises(example.AudienceNotEnforced):
            await _answer(world, conv, sink, spy)
    # A held answer is not kept: the second asked again.
    assert spy.ops() == ["ops.capabilities", "ops.capabilities"]
    assert (sink.posts, sink.told) == ([], [])


async def test_a_second_answer_reads_capabilities_no_more(world: ConversationWorld) -> None:
    sink, spy = Sink(), Spy(world.client._transport)
    conv = _conversation(world, world.teammate)
    for _ in range(2):
        assert await _answer(world, conv, sink, spy) == world.group
    assert spy.ops().count("ops.capabilities") == 1
    assert len(sink.posts) == 2
