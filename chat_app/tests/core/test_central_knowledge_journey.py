"""One central knowledge base serves each reader only what their upstream rights allow.

An organisation registers its drive, its handbook wiki and an observed team-spaces
source once each, people present their own accounts to the observed one, and a person's
own connection stores only what the central copies do not cover. Two people ask: the
one whose upstream rights open a page reads it under their own token once they consent,
and the other never sees it, in an answer, a line or a command. A team bot answers in
its team's private channel acting for the member who asked, under the team's audience.

The steps whose surface is the dashboard, the CLI or a bot's own requests enter as the
answers of the ops that serve them, journey fixtures `{op, answer}` that
`tests/unit/test_assistant_journey_fixtures.py` holds to each op's output model, and the
test asserts the fields the later steps use. The chat app's own steps run against the
fake Loom, the in-memory platform, the embedded store and a fixed clock, and its answers
replay the `ok` and `no_answer` stream fixtures.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from conftest import DELEGATING, RETURN_URL, T0
from fake_loom import STREAMS, FakeLoom, stream_events
from loom_chat_app import callback
from loom_chat_app.adapters.base import ConversationInfo, Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import grant_key
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import Readiness
from loom_chat_app.store.base import Store, Turn

from core.turns import PERSON, PRIVATE_TITLE, answers_asked, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

JOURNEYS = Path(__file__).resolve().parents[1] / "fixtures" / "journeys"
DASHBOARD = "https://loom.example.com"
TEAM = "group:platform-team"
CHANNEL = "channel-1"
# X, whose upstream rights open the per-item page P; Y, whose rights do not.
X, Y = PERSON, "member-2@example.com"
P_URI = "drive://platform-team/launch-plan"
TEAM_PREFIX = "drive://platform-team/"
UNSHARED = "drive://platform-team/oncall"
# Where a reader connects their account for the observed team spaces.
CONNECT_LINK = f"{DASHBOARD}/settings/connected-accounts?kind=notion"


def journey(name: str) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((JOURNEYS / f"{name}.json").read_text(encoding="utf-8"))
    return held


def answer_of(name: str) -> dict[str, Any]:
    found: dict[str, Any] = journey(name)["answer"]
    return found


def uris(search: dict[str, Any]) -> list[str]:
    return [h["source_uri"] for h in search["knowledge"]["results"]]


class _ConsentClock(datetime):
    """The callback's clock: a minute after the link was signed at `T0`."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> _ConsentClock:
        at = T0 + timedelta(minutes=1)
        return cls.fromtimestamp(at.timestamp(), tz)


def journey_config(base: ChatAppConfig, tmp_path: Path) -> ChatAppConfig:
    """The bot's config with consented delegation on, the team's private channel read
    under the team's group, and the dashboard's address."""
    assert base.loom.key_file is not None and base.delegation.state_key_file is not None
    return ChatAppConfig.model_validate(
        {
            "loom": {
                "url": str(base.loom.url),
                "org": "acme",
                "namespace": "handbook",
                "client_id": "chat-bot",
                "key_file": str(base.loom.key_file),
                "session_protection_dir": str(tmp_path / "session-protection-journey"),
            },
            "platform": {"adapter": "testing"},
            "store": {"embedded_file": str(tmp_path / "journey.db")},
            "identity": {"email_domains": ["example.com"], "owner_contact": "owner-1"},
            "readiness": {"status_file": str(tmp_path / "journey-ready.json")},
            "audience": {"map": {CHANNEL: TEAM}},
            "ui": {"dashboard_url": DASHBOARD},
            "delegation": {
                "enabled": True,
                "return_url": RETURN_URL,
                "state_key_file": str(base.delegation.state_key_file),
            },
        }
    )


async def test_one_central_source_serves_each_reader_only_what_their_upstream_rights_allow(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    delegation_config: ChatAppConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(callback, "datetime", _ConsentClock)
    ok = fake_loom.events
    no_answer = stream_events((STREAMS / "no_answer.jsonl").read_text(encoding="utf-8"))
    # The per-item page reads only under X's own token, on a client that declares session
    # protection.
    fake_loom.per_item = {"title": PRIVATE_TITLE}
    for user in ("member-1", "member-2"):
        platform.people[user] = member(user)
    platform.conversations[CHANNEL] = ConversationInfo("private", external=False)
    platform.members_of[CHANNEL] = ["member-1", "member-2"]
    fake_loom.members[TEAM] = {X, Y}
    cfg = journey_config(delegation_config, tmp_path)
    client = LoomClient(cfg)
    runner = Runner(
        cfg,
        store,
        platform,
        client,
        lambda: DELEGATING,
        holder="replica-a",
        clock=lambda: T0,
        monotonic=lambda: T0.timestamp(),
    )

    async def asked(key: str, requester: str, **where: Any) -> Turn:
        """`requester`'s question, run through both passes."""
        tid = await put(store, platform, key, thread_key=key, requester=requester, **where)
        await both_passes(store, runner)
        return await turn(store, tid)

    def in_channel(key: str, requester: str) -> Any:
        return asked(key, requester, conversation=CHANNEL, kind="mention")

    try:
        # Each upstream is registered once per permission path, and the list shows each
        # source's path: the drive read by the provider's permissions, the handbook
        # collection-wide with its acknowledgement, the team spaces observed.
        central = answer_of("central_sources")["sources"]
        paths = {s["name"]: (s["access"], s["access_rule"]["reader_policy"]) for s in central}
        assert paths == {
            "handbook": ("namespace", "collection_wide"),
            "shared-drive": ("mirrored", "source_permission_checked"),
            "team-spaces": ("observed", "presenters_listed"),
        }
        [handbook] = [s for s in central if s["name"] == "handbook"]
        assert handbook["access_rule"]["acknowledgement"] == "ok"
        # The drive's group entries find their members through the org identity source.
        evidence = answer_of("drive_group_evidence")["group_evidence"]
        assert (evidence["mode"], evidence["identity_source"]) == (
            "org",
            ["handbook", "org-directory"],
        )
        # The observed team spaces are kept beside the handbook on purpose.
        spaces = answer_of("team_spaces_duplicate")
        assert (spaces["access"], spaces["duplicate_reason"]) == (
            "observed",
            "second permission path",
        )
        # A second registration of the wiki, and a team admin's, are told where it is.
        added = answer_of("source_add_already_registered")
        [warning] = added["warnings"]
        assert (warning["code"], warning["registrations"]) == (
            "already_registered",
            [{"namespace": "handbook", "name": "handbook"}],
        )

        # People present their own accounts to the observed source, X among them.
        presentable = answer_of("presentable_wiki")["presentable"]
        assert [(p["id"], p["presenter_state"]) for p in presentable] == [
            ("src-team-spaces", "presenting")
        ]
        fake_loom.presentable = presentable

        # X's own connection stores only what the central copy does not cover.
        inspected = answer_of("personal_source_covered")
        assert inspected["covered"] == 12
        assert inspected["overlaps"] == [
            {"namespace": "handbook", "name": "shared-drive", "items": 12}
        ]

        # Y's search holds no hit of P and tells Y to connect; X's holds P, read whole.
        withheld = answer_of("search_page_withheld")
        assert P_URI not in uris(withheld)
        [note] = withheld["coverage"]["connect_to_read"]
        assert (note["name"], note["link"]) == ("team-spaces", CONNECT_LINK)
        assert uris(answer_of("search_page_cited")) == [P_URI]
        page = answer_of("fetch_page")
        assert (page["found"], page["source_uri"], page["complete"]) == (True, P_URI, True)

        # X's summary of P stays in X's own scope, with the dashboard's way to share it;
        # the team's summary of a page every member opens is stored in the team memory.
        kept = answer_of("memory_kept_own_scope")["withheld"]
        assert kept["kept_in"] == {"namespace": "handbook", "user_id": X}
        [way] = kept["ways_forward"]
        assert way["link"].startswith(f"{DASHBOARD}/")
        team_memory = answer_of("memory_labelled_team")
        assert (team_memory["namespace"], team_memory["label_checked"]) == ("platform-team", True)

        # Publishing X's summary to the team counts who would newly read P, and the
        # confirm sends the dry run's hash back; the request is what X reviews.
        preview = answer_of("publish_copy")["disclosure_preview"]
        assert (preview["target_readers"], preview["newly_reading"]) == (8, 3)
        confirm = {
            "memory_id": answer_of("memory_kept_own_scope")["memory_id"],
            "disclosure": {"target": "platform-team", "disclose_items": preview["items"]},
            "preview_sha256": preview["preview_sha256"],
        }
        assert "dry_run" not in confirm and len(confirm["preview_sha256"]) == 64
        request = answer_of("publish_request")["request"]
        assert (request["state"], request["target"]) == ("open", "platform-team")

        # The team bot is bound to the team's group and private channel, with the team
        # lead accountable. A member asks in the channel: one request acting for them
        # under the team's audience, declared, and the answer posted in the channel.
        [drive] = answer_of("binding_drive")["audience_admission"]["bindings"]
        assert (drive["group"], drive["conversation"], drive["accountable"]) == (
            TEAM,
            CHANNEL,
            "lead@example.com",
        )
        assert drive["members_within_bounds"] and drive["warnings"] == []
        start = len(platform.posts)
        done = await in_channel("c1", "member-2")
        assert (done.state, done.delivery) == ("posted", "thread")
        channel_ask = answers_asked(fake_loom)[-1]
        assert (channel_ask.delegated, channel_ask.protection, channel_ask.on_behalf_of) == (
            False,
            "v1",
            Y,
        )
        assert fake_loom.options[-1]["audience"] == TEAM
        [channel_answer] = [p for p in platform.posts[start:] if p.payload.entry == "answer"]
        assert channel_answer.target == Target(CHANNEL, "c1")
        assert "Deploy handbook" in channel_answer.text

        # The bot is registered again: readiness warns while Loom says it is not, and
        # stops once it is.
        check = Readiness(cfg, client, store, platform)
        fake_loom.registration = {**fake_loom.registration, "registered": False}
        state = await check.check_once()
        assert ("delegation_unregistered", "not_registered") in [
            (w.name, w.detail) for w in state.warnings
        ]
        fake_loom.registration = {**fake_loom.registration, "registered": True}
        state = await check.check_once()
        assert "delegation_unregistered" not in [w.name for w in state.warnings]

        # X in a direct message, before consenting: acting for X, declared, an answer that
        # leaves P out, and the consent line to X alone.
        fake_loom.events = no_answer
        start = len(platform.posts)
        done = await asked("d1", "member-1", conversation="dm-1")
        assert done.state == "posted"
        first = answers_asked(fake_loom)[-1]
        assert (first.delegated, first.protection, first.on_behalf_of) == (False, "v1", X)
        posted = platform.posts[start:]
        assert all(PRIVATE_TITLE not in p.text for p in posted)
        assert [p.payload.entry for p in posted if p.target == Target.dm("member-1")] == [
            "consent_line"
        ]
        assert [p for p in posted if p.target == Target.dm("member-2")] == []
        # X consents: the callback redeems the code with the state the link carried.
        [link] = fake_loom.consent_asked
        app = callback.app(cfg, store, client.bot_agent)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://chat.example.com") as c:
            query = urlencode({"code": "code-1", "state": link["client_state"]})
            consented = await c.get(f"{cfg.delegation.callback.path}?{query}")
        assert consented.status_code == 200
        held = await store.grant_get(platform.name, "workspace-1", "member-1", (grant_key(X),))
        fake_loom.grants[held[grant_key(X)]] = X
        # X's next question reads under X's token, declared, and cites P; X presents to
        # the observed source, so no connect line goes out.
        fake_loom.events = ok
        start = len(platform.posts)
        done = await asked("d2", "member-1", conversation="dm-1")
        assert done.state == "posted"
        second = answers_asked(fake_loom)[-1]
        assert (second.delegated, second.protection, second.on_behalf_of) == (True, "v1", "")
        [x_answer] = [p for p in platform.posts[start:] if p.payload.entry == "answer"]
        assert PRIVATE_TITLE in x_answer.text
        assert not any(p.payload.entry.startswith("connect_line") for p in platform.posts)

        # Y's sources command lists the observed source acting for Y, which tells no
        # presenter state, X's least of all.
        start = len(platform.posts)
        await asked("y1", "member-2", conversation="dm-2", text="sources")
        y_posts = platform.posts[start:]
        [y_section] = [p for p in y_posts if p.payload.entry == "sources_observed_heading"]
        assert f"team-spaces (notion) — {CONNECT_LINK}" in y_section.text
        assert ": connected" not in y_section.text

        # The team bot's narrowed reads hold only the team's pages.
        assert all(u.startswith(TEAM_PREFIX) for u in uris(answer_of("search_link_prefix")))

        # The observed team spaces in the channel: items are admitted only while every
        # member presents, and the team lead's own state is shown.
        [wiki] = answer_of("binding_wiki")["audience_admission"]["bindings"]
        assert (wiki["members"], wiki["members_presenting"], wiki["accountable_presenting"]) == (
            8,
            6,
            True,
        )
        assert wiki["warnings"] == ["members_not_presenting"]
        # Once all present, a member's channel question is again acting for them,
        # declared, under the team's audience, and posted in the channel.
        done = await in_channel("c2", "member-2")
        assert (done.state, done.delivery) == ("posted", "thread")
        again = answers_asked(fake_loom)[-1]
        assert (again.delegated, again.protection, again.on_behalf_of) == (False, "v1", Y)
        assert fake_loom.options[-1]["audience"] == TEAM

        # A page unshared upstream leaves the team's search.
        assert UNSHARED in uris(answer_of("search_link_prefix"))
        assert UNSHARED not in uris(answer_of("search_after_unshare"))
    finally:
        await client.close()

    # Nobody read an item their upstream rights do not allow: Y saw P in no answer, line
    # or command, and every channel answer was a request acting for its asker.
    y_places = {Target(CHANNEL, "c1"), Target(CHANNEL, "c2"), Target.dm("member-2")}
    y_places |= {p.target for p in platform.posts if p.target.conversation == "dm-2"}
    for post in platform.posts:
        if post.target in y_places:
            assert PRIVATE_TITLE not in post.text, post.payload.entry
    channel_asks = [
        (s, o)
        for s, o in zip(answers_asked(fake_loom), fake_loom.options, strict=True)
        if o.get("audience") == TEAM
    ]
    assert len(channel_asks) == 2
    assert all(not s.delegated and s.on_behalf_of == Y for s, _ in channel_asks)
