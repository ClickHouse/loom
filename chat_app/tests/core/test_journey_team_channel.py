"""A team channel's answer never shows what only the member who asked reads.

The chat app answers in a team's private conversation under the team's group while every
member is in it, and in a public conversation, or once a member outside the group joins,
under the open principal; what the audience left out is told to the asker alone. A bot
built from the migration guide's example (`sdk/python/examples/migrate_agent_framework.py`)
does the same. The chat route answers with the stream fixtures: once citing a drive file
that Loom admits under the team's group, since every member and the accountable person of
the app's binding read it, and once with the text of an answer read without the audience,
which names the document only the asker reads. Every other Loom answer is a journey fixture
`{op, answer}`, which `tests/unit/test_assistant_journey_fixtures.py` holds to its op's
output model.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from conftest import Clock
from fake_loom import ABSENT, FakeLoom
from loom import Agent
from loom.audience import WITHHELD_FOR_AUDIENCE
from loom_chat_app import audience
from loom_chat_app.adapters.base import ConversationInfo, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.audience import Resolution
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import Readiness
from loom_chat_app.store.base import Store, Turn

from core.turns import QUESTION, audience_pass, both_passes, passed, placed, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

ROOT = Path(__file__).resolve().parents[3]
JOURNEYS = Path(__file__).resolve().parents[1] / "fixtures" / "journeys"
TEAM = "group:team"
PRIVATE, PUBLIC = "channel-1", "channel-2"
AUDIENCE = {"map": {PRIVATE: TEAM, PUBLIC: TEAM}, "private": "everyone"}
OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
NAMESPACES = ["team-docs"]
# What only the member who asked reads: Loom withholds it from the team's audience, and an
# answer read without that audience names it.
RESTRICTED = ("Board renewal draft", "docs/board-renewal.md")
UNSCOPED = f"The renewal plan is due Friday, as the {RESTRICTED[0]} ({RESTRICTED[1]}) says."
# Neither a citation number nor a part of a source's date in the answer posted.
WITHHELD = 4
# A drive source's file Loom admits under the team's group: every member of the team and
# the binding's accountable person read it. The file one member cannot read is
# `WITHHELD_FILE`, which Loom leaves out of the team's answer.
ADMITTED: dict[str, Any] = {
    "anchor": "",
    "authority": "",
    "complete": False,
    "created_at": "",
    "date": "2026-03-02T10:00:00+00:00",
    "date_kind": "modified",
    "decision": None,
    "discussion": "",
    "doc_sets": [],
    "fetched_at": None,
    "kind": "doc",
    "link": "https://drive.example.com/file/release-plan",
    "modified_at": "2026-03-02T10:00:00+00:00",
    "namespace": "team-docs",
    "operation": "",
    "operation_title": "",
    "origin": None,
    "parameter_digest": "",
    "reason": "",
    "ref": "drive/release-plan",
    "row_count": None,
    "snippet": "The release plan is due Friday.",
    "source": "drive",
    "source_kind": "gdrive",
    "sql_digest": "",
    "status": "",
    "synced_at": "2026-03-02T10:05:00+00:00",
    "tags": [],
    "text": "[doc:drive/release-plan \u00a7 Plan]",
    "title": "Team release plan",
    "topic": "",
    "verified": True,
}
WITHHELD_FILE = ("Compensation review", "drive/compensation-review")


def journey(name: str) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((JOURNEYS / f"{name}.json").read_text(encoding="utf-8"))
    return held


def load_example() -> ModuleType:
    path = ROOT / "sdk" / "python" / "examples" / "migrate_agent_framework.py"
    spec = importlib.util.spec_from_file_location("migrate_agent_framework_journey", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass reads the module that defines it
    spec.loader.exec_module(module)
    return module


class Sink:
    """Where the bot's answer goes: the shared post, the asker, the run's log."""

    def __init__(self) -> None:
        self.posted: list[str] = []
        self.told: list[str] = []
        self.logged: list[str] = []

    async def post(self, text: str) -> None:
        self.posted.append(text)

    async def tell(self, text: str) -> None:
        self.told.append(text)


def stream_coverage(fake_loom: FakeLoom, withheld: dict[str, int]) -> dict[str, Any]:
    """The coverage the chat route's stream carries, with `withheld` counted."""
    [cited] = [e for e in fake_loom.events if isinstance(e, dict) and "coverage" in e]
    coverage: dict[str, Any] = cited["coverage"]
    return {**coverage, "withheld": withheld}


def digit_runs(text: str) -> set[int]:
    return {int(run) for run in re.findall(r"\d+", text)}


async def test_a_team_channel_answer_never_shows_what_only_the_member_reads(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_config: Callable[..., ChatAppConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.conversations[PRIVATE] = ConversationInfo("private", external=False)
    platform.members_of[PRIVATE] = ["member-1", "member-2"]
    platform.conversations[PUBLIC] = ConversationInfo("public", external=False)
    platform.members_of[PUBLIC] = ["member-1", "member-2"]
    fake_loom.who = {"namespaces": ["handbook", *NAMESPACES]}
    fake_loom.capabilities = {
        **fake_loom.capabilities,
        "ops": [
            {
                "name": "assistant.ask",
                "request_fields": ["question", "turn_key", "audience", "namespaces"],
            }
        ],
    }
    cfg = make_config(identity=OWNER, audience=AUDIENCE)
    cfg = cfg.model_copy(update={"loom": cfg.loom.model_copy(update={"namespaces": NAMESPACES})})
    resolved: list[Resolution] = []
    resolve = audience.resolve

    def recorded(*args: Any, **kwargs: Any) -> Resolution:
        res = resolve(*args, **kwargs)
        resolved.append(res)
        return res

    monkeypatch.setattr(audience, "resolve", recorded)
    request_ids: list[str] = []  # a note names its turn's random request id
    client = LoomClient(cfg)
    try:
        # 1. Config: the public conversation the map lists is warned of, and read under
        # the workspace's principal.
        now = time.time()
        check = Readiness(cfg, client, store, platform, clock=lambda: now)
        await audience_pass(check)
        state = await passed(check)
        assert state.ready
        assert [(w.name, w.detail) for w in state.warnings] == [("audience_map_public", PUBLIC)]
        mono = Clock()
        directory = audience.Directory(platform, cfg.audience, clock=mono)
        runner = Runner(
            cfg, store, platform, client, check.current, holder="replica-a", directory=directory
        )
        runner.membership = audience.MembershipCheck(
            platform, directory, client, cfg.audience, clock=mono
        )

        async def mention(conversation: str, key: str) -> Turn:
            tid = await put(
                store, platform, key, conversation=conversation, thread_key=key, kind="mention"
            )
            await both_passes(store, runner)
            done = await turn(store, tid)
            request_ids.append(done.request_id)
            return done

        done = await mention(PUBLIC, "m1")
        assert (done.state, done.delivery) == ("posted", "thread")
        assert (resolved[-1].audience, resolved[-1].rule) == ("everyone", "workspace")
        assert fake_loom.options[-1]["audience"] == "everyone"
        assert fake_loom.members_asked == []

        # 2. The membership check: every member of the private conversation is in the team.
        fake_loom.members_answer = journey("team_channel_members_in_all")["answer"]
        fake_loom.coverage = stream_coverage(fake_loom, {"audience": WITHHELD})
        start = len(platform.posts)
        done = await mention(PRIVATE, "m2")
        assert (done.state, done.delivery) == ("posted", "thread")
        assert (resolved[-1].audience, resolved[-1].delivery, resolved[-1].rule) == (
            TEAM,
            "thread",
            "map",
        )
        # Asked once to read the question, and again past the kept result just before the
        # answer is posted.
        first, asked = fake_loom.members_asked
        assert first == asked
        persons = ["member-1@example.com", "member-2@example.com"]
        assert (asked["group"], asked["persons"]) == (TEAM, persons)

        # 3. The chat route: the request acts for the asker and reads for the team.
        assert fake_loom.headers[-1]["X-Loom-On-Behalf-Of"] == "member-1@example.com"
        sent = fake_loom.options[-1]
        assert (sent["namespaces"], sent["audience"]) == (NAMESPACES, TEAM)

        # 4. The answer goes to the thread with its shared hit; the note to the asker alone.
        thread = Target(PRIVATE, "m2")
        assert placed(platform)[start:] == [
            ("answer", thread, ""),
            ("withheld_for_audience", thread, "member-1"),
        ]
        assert "Deploy handbook" in platform.posts[start].text

        # 4b. A drive source of the namespace enrols the app under the team's group: Loom
        # serves under the group the file every member and the binding's accountable person
        # read, and withholds the one a member cannot read. The thread gets the first; the
        # second is in no post, and only the asker hears that something was left out.
        fake_loom.echo = {"citations": [ADMITTED]}
        fake_loom.answers[QUESTION] = f"The release plan is due Friday {ADMITTED['text']}."
        start = len(platform.posts)
        done = await mention(PRIVATE, "m2b")
        assert (done.state, done.delivery) == ("posted", "thread")
        assert fake_loom.options[-1]["audience"] == TEAM
        thread = Target(PRIVATE, "m2b")
        assert placed(platform)[start:] == [
            ("answer", thread, ""),
            ("withheld_for_audience", thread, "member-1"),
        ]
        assert ADMITTED["title"] in platform.posts[start].text
        fake_loom.echo = {}
        del fake_loom.answers[QUESTION]

        # 5. An answer that does not echo the team's audience, read as a server that
        # ignored it reads, for the asker alone, names what only the asker reads: it is
        # never posted.
        fake_loom.echo = {"audience": ABSENT}
        fake_loom.answers[QUESTION] = UNSCOPED
        start = len(platform.posts)
        done = await mention(PRIVATE, "m3")
        assert fake_loom.questions[-1] == QUESTION
        assert (done.state, done.reason) == ("failed", "audience_echo")
        assert placed(platform)[start:] == [("unavailable", Target(PRIVATE, "m3"), "")]
        fake_loom.echo = {}
        del fake_loom.answers[QUESTION]

        # 6. A member outside the team joins: once the kept check lapses, the next answer
        # is read under the open principal, and only the asker hears what it left out.
        platform.members_of[PRIVATE].append("member-3")
        fake_loom.members_answer = journey("team_channel_members_in_outsider")["answer"]
        mono.now += cfg.audience.membership_cache_s + 1
        start = len(platform.posts)
        done = await mention(PRIVATE, "m4")
        assert (done.state, done.delivery) == ("posted", "thread")
        assert (resolved[-1].audience, resolved[-1].rule) == ("everyone", "private")
        assert fake_loom.members_asked[-1]["persons"][-1] == "member-3@example.com"
        assert fake_loom.options[-1]["audience"] == "everyone"
        thread = Target(PRIVATE, "m4")
        assert placed(platform)[start:] == [
            ("answer", thread, ""),
            ("withheld_for_audience", thread, "member-1"),
        ]
    finally:
        await client.close()

    # 7. A framework bot answers the same conversation as the guide's example does.
    example = load_example()
    served = {
        f"/v1/{held['op']}": held["answer"]
        for held in map(
            journey,
            (
                "team_channel_capabilities",
                "team_channel_members_in_outsider",
                "team_channel_search_open",
            ),
        )
    }
    sent: list[tuple[str, str]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, request.headers.get("X-Loom-Audience", "")))
        return httpx.Response(200, json=served[request.url.path])

    agent = Agent("acme", "handbook", "helper", api_key="token-1", base_url="http://loom.test")
    agent.transport._client._transport = httpx.MockTransport(serve)
    conv = example.Conversation(
        asker="user:member-1@example.com",
        members=("member-1@example.com", "member-3@example.com"),
        public=False,
        group=TEAM,
        open_principal="everyone",
    )
    bot, headless = Sink(), Sink()
    try:
        question = "When is the quarterly renewal plan due?"
        delivery = example.Delivery(bot.post, bot.tell, bot.logged.append)
        assert await example.answer_in_conversation(agent, question, conv, delivery) == "everyone"
        alone = example.Delivery(headless.post, None, headless.logged.append)
        assert await example.answer_in_conversation(agent, question, conv, alone) == "everyone"
    finally:
        await agent.close()
    # The second answer reads neither the capabilities nor the membership again.
    assert sent == [
        ("/v1/ops.capabilities", ""),
        ("/v1/identity.members_in", ""),
        ("/v1/search.query", "everyone"),
        ("/v1/search.query", "everyone"),
    ]
    handbook = "Renewal handbook (docs/renewal-handbook.md)"
    assert (bot.posted, bot.told, bot.logged) == ([handbook], [WITHHELD_FOR_AUDIENCE], [])
    assert (headless.posted, headless.told) == ([handbook], [])
    assert headless.logged == ["withheld for the audience: 1"]

    # 8. No post holds the withheld document, a withheld count or a coverage summary.
    search = served["/v1/search.query"]["coverage"]
    surfaces = [
        ([p.text for p in platform.posts], WITHHELD),
        ([*bot.posted, *bot.told, *headless.posted], search["withheld"]["audience"]),
    ]
    summaries = {stream_coverage(fake_loom, {})["summary"], search["summary"]}
    for texts, count in surfaces:
        for text in texts:
            assert not any(held in text for held in (*RESTRICTED, *WITHHELD_FILE, *summaries)), text
            for request_id in request_ids:
                text = text.replace(request_id, "")
            assert count not in digit_runs(text), text
