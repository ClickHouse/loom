"""A `slack` source of private channels: the deployment switch, the restricted namespace,
one audience per workspace, member versus namespace access and the attestation the
latter needs, access fixed at add, the gate, what MCP says instead of taking the
attestation, and the confirmation of a waiting private channel, over the in-memory
registry and the fake Slack of `test_knowledge_source_slack`."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pydantic
import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceRotateInput,
)
from server.knowledge.app import mining_notice, mirrors, slack_sources, source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds, mining
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds.slack import AUDIENCE_ATTESTATION
from server.knowledge.domain.slack import MINING_ON_AT, MINING_PENDING_NOTICE
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.domain.decision_scope import DECISION_SCOPE_MIGRATION
from server.settings import settings
from server.transport import mcp_op
from tests.unit.slack_fake import OTHER_TOKEN, PRIVATE_SCOPES, SCOPES, TEAM, TOKEN
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    TITLE,
    _add,
    _refusal,
    _stored,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import (
    _chat_mined_by_default as _chat_mined_by_default,  # the fixture
)
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

SECRET = "G0123SECR"
OTHER_SECRET = "G0123TWO1"
MIRROR = "acl-0123456789abcdef01234567"
ENSURE_MIRROR = mirrors.ensure_mirror  # the real one, which `private` replaces
MEMBERS = {"private_channels": {"access": "members"}}
NAMESPACE = {"private_channels": {"access": "namespace"}, "audience_attested": True}


@pytest.fixture
def private(world: _World, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The switches on, the namespace restricted, sign-in on, a private channel the app is
    in, a token of the private scopes and the namespace's mirror. `classified` holds what
    the classification read answers (`answer`: a bool, or an exception it raises) and the
    directory row's `kind`."""
    monkeypatch.setattr(settings, "knowledge_slack_private_channels_enabled", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    classified: dict[str, Any] = {"answer": True, "kind": ""}

    async def _restricted(org: str, namespace: str) -> bool:
        answer = classified["answer"]
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    async def _row(org: str, namespace: str) -> dict[str, Any]:
        return {"org": org, "namespace": namespace, "kind": classified["kind"]}

    monkeypatch.setattr(slack_sources.namespace_classification, "is_restricted", _restricted)
    monkeypatch.setattr(slack_sources.registration, "namespace_row", _row)
    world.slack.scopes = PRIVATE_SCOPES
    world.slack.channel(SECRET, "secret-project", private=True)

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(mirrors, "live_mirror", _mirror)
    # A member-access source's own state is read under its mirror (`mirror_state`).
    monkeypatch.setattr(source_sync, "store", world.store)
    return classified


def _private_add(options: dict[str, Any], **kw: Any) -> KnowledgeSourceAddInput:
    body: dict[str, Any] = {"links": None, "items": [{"type": "channel", "id": SECRET}]}
    return _add(kind_options=options, **(body | kw))


def _added(world: _World, options: dict[str, Any], **kw: Any) -> Any:
    out = asyncio.run(app.handle_knowledge_source_add(_private_add(options, **kw)))
    world.slack.requests.clear()
    return out


# ---- the switch, the namespace, the gate -------------------------------------------------


def test_the_switch_off_refuses_every_private_option_before_any_slack_request(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_slack_private_channels_enabled", False)
    public = [{"type": "channel", "id": DESIGN}]
    for options, items in (
        (MEMBERS, None),
        (NAMESPACE, None),
        ({"audience_attested": True}, public),
    ):
        sent = _private_add(options, **({"items": items} if items else {}))
        refused = _refusal(app.handle_knowledge_source_add(sent))
        assert refused["reason"] == "private_channels_disabled"
        assert "knowledge_slack_private_channels_enabled" in refused["message"]
    assert world.slack.requests == []
    asyncio.run(app.handle_knowledge_source_add(_add()))
    refused = _refusal(app.handle_knowledge_source_update(_update(kind_options=MEMBERS)))
    assert refused["reason"] == "private_channels_disabled"


def test_private_channels_go_only_to_a_restricted_namespace(
    world: _World, private: dict[str, Any]
) -> None:
    private["answer"] = False
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert (refused["reason"], refused["code"]) == ("namespace_not_restricted", "BAD_CONFIG")
    assert f"'{NS}' is not restricted" in refused["message"]
    # An unread classification refuses, never a guess.
    private["answer"] = ClassificationUnavailable("directory down")
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["code"] == "BACKEND_UNAVAILABLE"
    assert world.slack.requests == []
    assert (ORG, NS, "eng-slack") not in world.store.rows


@pytest.mark.parametrize(
    ("kind", "reason", "writer"),
    [
        ("code", "restrict_repository", "code.repo.set_access"),
        ("tracker", "restrict_tracker", "tracker source's mapping"),
    ],
)
def test_a_namespace_another_op_can_widen_takes_no_private_channels(
    world: _World, private: dict[str, Any], kind: str, reason: str, writer: str
) -> None:
    """Fails when a restricted repository or tracker namespace takes private channels:
    the op that writes its classification can make it standard again, and then group
    grants, `*` tokens and org-readable rules read what the source copied."""
    private["kind"] = kind
    for options in (MEMBERS, NAMESPACE):
        refused = _refusal(app.handle_knowledge_source_add(_private_add(options)))
        assert (refused["reason"], refused["code"]) == (reason, "BAD_CONFIG")
        assert writer in refused["message"]
    assert world.slack.requests == []
    assert (ORG, NS, "eng-slack") not in world.store.rows


def test_an_add_below_the_gate_waits_and_at_it_passes(
    world: _World, private: dict[str, Any]
) -> None:
    world.fleet.update(ready=False, runs=domain.SLACK_PRIVATE_MIGRATION - 1)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["code"] == "OVERLOADED"
    assert domain.SLACK_PRIVATE_MIGRATION in world.fleet["asked"]
    # A dry run writes nothing, so it does not wait for the gate's own check.
    world.fleet["runs"] = domain.SLACK_PRIVATE_MIGRATION
    _added(world, MEMBERS)
    assert _stored(world).access == domain.MIRRORED_ACCESS


def test_the_gate_names_its_migration_file() -> None:
    from tests.unit.test_knowledge_source_slack import MIGRATIONS

    names = [p.name for p in MIGRATIONS.glob("*_slack_private_channels_gate.sql")]
    assert names == [f"{domain.SLACK_PRIVATE_MIGRATION:03d}_slack_private_channels_gate.sql"]


# ---- access ------------------------------------------------------------------------------


def test_member_access_keeps_the_source_and_its_channels_in_the_mirror(
    world: _World, private: dict[str, Any]
) -> None:
    out = _added(world, MEMBERS)
    src = _stored(world)
    assert (src.access, src.kind_options) == (domain.MIRRORED_ACCESS, MEMBERS)
    assert domain.slack_mirrored(src) and not mining.served_mines(src)
    assert out.access_rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
    # The namespace row names no private channel: its entries are under the mirror.
    assert SECRET not in world.store.states["eng-slack"]["detail"]
    held = json.loads(world.store.states[src.source_id]["detail"])
    assert held["slack_channels"][SECRET]["name"] == "secret-project"
    # The notice says who can find the copies.
    assert "People who are not members of this channel cannot find them." in out.notice


MODEL_READS = "A language model reads them"


def _secret_doc(src: KnowledgeSource) -> str:
    """A thread of the private channel as the namespace's mirror stores it."""
    return f"slack://{TEAM}/{SECRET}/1765620000.000100#{src.source_id}"


def _hold(src: KnowledgeSource) -> str:
    return asyncio.run(mining_notice.notice_hold(ORG, src, _secret_doc(src)))


def test_member_access_needs_sign_in_and_its_notice_names_the_switch_it_stores(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a member-access add's notice names mining its controls do not turn on,
    or leaves out mining they do, so a channel is mined that was never told."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "members_need_auth"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    for on in (False, True):
        world.store.rows.clear()
        out = _added(world, MEMBERS, mine_decisions=on)
        src = _stored(world)
        # A per-item source's switch is in its controls, never its row's.
        assert not mining.served_mines(src)
        assert slack_sources.notice_mines(src, world.controls_of(src)) is on
        assert (MODEL_READS in out.notice) is on
        assert _hold(src) == ("" if on else "notice")


def test_a_member_access_channel_turned_on_is_mined_once_a_notice_naming_it_is_confirmed(
    world: _World, private: dict[str, Any]
) -> None:
    """Fails when a per-item source's mining turned on mines a channel whose members were
    told a notice without it, or never mines it once a notice that names it was posted
    there and confirmed."""
    _added(world, MEMBERS, mine_decisions=False)
    src = _stored(world)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert MODEL_READS in out.notice and out.hint == slack_sources.MINING_NOTICE_HINT
    # Its channel waits under the mirror, where its entries live, for a notice naming it.
    held = json.loads(world.store.states[src.source_id]["detail"])
    assert held["slack_channels"][SECRET]["mining_notice"] == "pending"
    assert held[MINING_ON_AT] and _hold(src) == "notice"
    refused = _refusal(app.handle_knowledge_source_update(_update(confirm_channels=[SECRET])))
    assert refused["channels"][0]["status"] == MINING_PENDING_NOTICE
    confirmed = asyncio.run(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[SECRET], members_notified=True)
        )
    )
    assert confirmed.confirmed == [SECRET] and MODEL_READS in confirmed.notice
    assert _hold(src) == ""


def test_mining_turned_on_while_an_added_channel_is_probed_refuses_the_update(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a member-access source's update stores an added channel as told of
    mining after an admin turned the source's mining on, in its controls, while the channel
    was probed: the notice the caller attested did not name mining, so the channel would
    be mined with its members never told."""
    _added(world, MEMBERS, mine_decisions=False)
    src = _stored(world)
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    probe = slack_sources.source_probes.probe

    async def probed(*args: Any, **kw: Any) -> Any:
        found = await probe(*args, **kw)
        await app.handle_knowledge_source_update(_update(mine_decisions=True))
        return found

    monkeypatch.setattr(slack_sources.source_probes, "probe", probed)
    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    assert _refusal(app.handle_knowledge_source_update(added))["code"] == "OVERLOADED"
    assert slack_sources.notice_mines(src, world.controls_of(src))  # the admin's switch held
    own = json.loads(world.store.states[src.source_id]["detail"])
    assert OTHER_SECRET not in own["slack_channels"]


@pytest.mark.parametrize("sent", [{"mine_decisions": True}, {"mining": {"daily_budget_usd": 5}}])
def test_member_access_mining_waits_for_the_scope_gate_before_any_slack_request(
    world: _World, private: dict[str, Any], sent: dict[str, Any]
) -> None:
    """Fails when a source kept in the mirror stores mining turned on or mining options
    before every process reads a decision of an item's list origin through the item's
    list, or is refused only after Slack was asked."""
    world.fleet.update(ready=False, runs=DECISION_SCOPE_MIGRATION - 1)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS, **sent)))
    assert refused["code"] == "OVERLOADED"
    assert DECISION_SCOPE_MIGRATION in world.fleet["asked"]
    assert world.slack.requests == [] and world.store.rows == {}


def test_member_access_needs_mirrored_sources_and_namespace_access_does_not(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Member access keeps each channel's copies in the namespace's mirror, which this
    deployment makes only with mirrored sources on; namespace access keeps none there."""
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "mirrored_sources_off"
    assert "knowledge_mirrored_sources_enabled" in refused["message"]
    assert world.slack.requests == [] and world.store.states == {}
    _added(world, NAMESPACE)
    assert _stored(world).access != domain.MIRRORED_ACCESS


def test_member_access_whose_mirror_latch_cannot_be_set_answers_503_and_adds_nothing(
    world: _World,
    private: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    mirror_latch_world: Any,
) -> None:
    """Fails when an add that makes the namespace's mirror makes it, or keeps the source,
    while the deployment's mirror latch cannot be set, or answers that as a 500 rather than
    a 503 a resend may pass."""

    async def _no_mirror(org: str, namespace: str) -> str:
        return ""

    async def _add_mirror(*a: Any, **kw: Any) -> None:
        raise AssertionError("a mirror was made without the latch")

    monkeypatch.setattr(mirrors, "ensure_mirror", ENSURE_MIRROR)
    monkeypatch.setattr(mirrors, "live_mirror", _no_mirror)
    monkeypatch.setattr(mirrors, "add_mirror", _add_mirror)
    monkeypatch.setattr(
        mirror_latch_world, "query_one", AsyncMock(side_effect=ConnectionError("peer"))
    )
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert (refused["code"], refused["retry_after_s"]) == ("BACKEND_UNAVAILABLE", 5)
    assert world.store.rows == {} and not mirror_latch_world.enabled


def test_namespace_access_needs_a_person_s_attestation(
    world: _World, private: dict[str, Any]
) -> None:
    unattested = {"private_channels": {"access": "namespace"}}
    refused = _refusal(app.handle_knowledge_source_add(_private_add(unattested)))
    assert refused["reason"] == "audience_not_attested"
    assert f"every reader of '{NS}'" in refused["message"]
    refused = _refusal(
        app.handle_knowledge_source_add(_private_add({**MEMBERS, "audience_attested": True}))
    )
    assert refused["reason"] == "audience_attested"


def test_an_attested_namespace_source_stores_and_audits_the_attestation(
    world: _World, private: dict[str, Any]
) -> None:
    out = _added(world, NAMESPACE)
    src = _stored(world)
    assert src.access == domain.NAMESPACE_ACCESS
    stored = src.kind_options["audience_attested"]
    assert set(stored) == {"at", "sha256"}
    assert stored["sha256"] == sha256_text(AUDIENCE_ATTESTATION)
    subject = app.source_add_audit_subject(_private_add(NAMESPACE), out.model_dump())
    assert subject["audience_attestation"] == {"sha256": sha256_text(AUDIENCE_ATTESTATION)}
    assert f"people and agents with access to {TITLE}" in out.notice
    assert "including people who are not members of this channel" in out.notice
    # List and inspect answer the attestation as a flag, and the access as stored.
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    for entry in (listed.sources[0], inspected):
        options = entry.kind_options
        assert options is not None
        assert options.audience_attested is True
        assert options.private_channels is not None
        assert options.private_channels.access == "namespace"


def test_an_update_never_changes_the_access(world: _World, private: dict[str, Any]) -> None:
    _added(world, MEMBERS)
    for options in (NAMESPACE, {"private_channels": {"access": "members"}}):
        refused = _refusal(app.handle_knowledge_source_update(_update(kind_options=options)))
        assert refused["reason"] == "access_fixed"


def test_a_waiting_full_request_stays_full_when_a_channel_is_added(
    world: _World, private: dict[str, Any]
) -> None:
    """Fails when a member-access source's update looks for the waiting request in its
    mirror row, which never holds it: a channel added after a deeper backfill would ask
    a plain sync over the full one, and the older history of the channels it had would
    never be read."""
    _added(world, MEMBERS)
    deeper = _update(backfill_days=90, members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(deeper))
    assert json.loads(world.store.states["eng-slack"]["detail"])["full"] is True
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(added))
    row = json.loads(world.store.states["eng-slack"]["detail"])
    assert row["full"] is True and row["requested_at"]
    own = json.loads(world.store.states[_stored(world).source_id]["detail"])
    assert OTHER_SECRET in own["slack_channels"] and "full" not in own


def test_a_rotation_stops_the_revoked_clock_where_the_turn_keeps_it(
    world: _World, private: dict[str, Any]
) -> None:
    """Fails when a rotation clears the clock in the namespace row of a member-access
    source, whose turn keeps it under the mirror: the old token's refusals would still
    count, and a new token refused too would purge the copies earlier than promised."""
    _added(world, MEMBERS)
    src = _stored(world)
    own = json.loads(world.store.states[src.source_id]["detail"])
    running = own | {"revoked_since": "2026-03-01T00:00:00+00:00"}
    asyncio.run(
        world.store.write_state(
            ORG, MIRROR, src.source_id, source_id=src.source_id, state_value="", detail=running
        )
    )
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="eng-slack", credential=TOKEN)
    asyncio.run(app.handle_knowledge_source_rotate(body))
    own = json.loads(world.store.states[src.source_id]["detail"])
    assert (own["revoked_since"], own["revoked_purged_at"]) == ("", "")
    assert own["slack_channels"] == running["slack_channels"]
    assert "revoked_since" not in json.loads(world.store.states["eng-slack"]["detail"])


def test_a_namespace_reads_either_the_public_or_the_private_channels_of_a_workspace(
    world: _World, private: dict[str, Any]
) -> None:
    # A public source's token holds no private scope.
    world.slack.tokens[OTHER_TOKEN] = (SCOPES, TEAM)
    asyncio.run(app.handle_knowledge_source_add(_add(name="public-slack", credential=OTHER_TOKEN)))
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "workspace_audience_mixed"
    assert "public-slack reads this workspace's public channels" in refused["message"]
    # The other order is refused alike.
    world.store.rows.pop((ORG, NS, "public-slack"))
    _added(world, MEMBERS)
    refused = _refusal(
        app.handle_knowledge_source_add(_add(name="public-slack", credential=OTHER_TOKEN))
    )
    assert refused["reason"] == "workspace_audience_mixed"
    assert "eng-slack reads this workspace's private channels" in refused["message"]


def test_the_check_runs_again_under_the_lease(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []
    real = slack_sources.require_one_audience

    async def _counted(*args: Any, **kw: Any) -> None:
        calls.append(kw["private"])
        await real(*args, **kw)

    monkeypatch.setattr(slack_sources, "require_one_audience", _counted)
    _added(world, MEMBERS)
    assert calls == [True, True]


def test_a_private_source_s_channel_must_be_a_private_channel_the_app_is_in(
    world: _World, private: dict[str, Any]
) -> None:
    world.slack.channel("G0123GDMS", "mpdm-a--b", private=True, mpim=True)
    # Slack answers a private channel the app is not in as one that does not exist.
    world.slack.channel(OTHER_SECRET, "secret-two", private=True, member=False)
    for cid, reason in (
        (DESIGN, "channel_public"),
        ("G0123GDMS", "not_a_channel"),
        (OTHER_SECRET, "not_in_channel"),
    ):
        refused = _refusal(
            app.handle_knowledge_source_add(
                _private_add(MEMBERS, items=[{"type": "channel", "id": cid}])
            )
        )
        assert (refused["code"], refused["reason"]) == ("SOURCE_UNREACHABLE", reason)
    # A G id is a channel item only of a source of private channels.
    with pytest.raises(Exception, match="not a public channel id"):
        domain.parse_items("slack", [{"type": "channel", "id": SECRET}])
    assert domain.parse_items("slack", [{"type": "channel", "id": SECRET}], private=True) == [
        {"type": "channel", "id": SECRET}
    ]
    refused = _refusal(
        app.handle_knowledge_source_add(_add(items=[{"type": "channel", "id": SECRET}], links=None))
    )
    assert "not a public channel id" in refused["message"]


# ---- the wire and MCP --------------------------------------------------------------------


def test_the_wire_takes_the_options_and_refuses_another_access() -> None:
    sent = _add(kind_options={**MEMBERS, "audience_attested": True}).kind_options
    assert sent is not None and sent.private_channels is not None
    assert sent.private_channels.access == "members" and sent.audience_attested is True
    with pytest.raises(pydantic.ValidationError):
        _add(kind_options={"private_channels": {"access": "all"}})
    keys = {o.key for o in kinds.SPECS["slack"].options}
    assert {"private_channels", "audience_attested"} <= keys
    assert kinds.PERSON_ONLY == frozenset(
        {
            "audience_attested",
            "private_repositories_attested",
            "private_teams_attested",
            "terms_attestation",
        }
    )


def test_mcp_names_the_dashboard_and_the_cli_instead_of_taking_the_attestation() -> None:
    instead = mcp_op._PERSON_FIELD_INSTEAD["audience_attested"]
    assert "--namespace <ns> --name <source>" in instead
    assert "--private-channels namespace --audience-attested" in instead
    assert "dashboard" in instead
    teams = mcp_op._PERSON_FIELD_INSTEAD["private_teams_attested"]
    assert "the dashboard (Add a source, Private teams)" in teams
    assert "--private-teams-attested" in teams


# ---- confirming a waiting private channel ------------------------------------------------


def _waiting(world: _World, src: KnowledgeSource, cid: str) -> None:
    """`cid` waits for its notice under `src`'s follow item, in the state its turn keeps."""
    key = src.source_id if domain.slack_mirrored(src) else src.name
    detail = json.loads(world.store.states[key]["detail"])
    detail.setdefault("slack_channels", {})[cid] = {
        "name": "secret-project",
        "follow": "pending_notice",
        "followed_since": "2026-12-13T10:00:00+00:00",
        "pending_since": "2026-12-13T10:00:00+00:00",
    }
    world.store.states[key] = {"state_value": "", "detail": json.dumps(detail)}


def test_a_waiting_g_channel_is_confirmed_only_on_a_private_source(
    world: _World, private: dict[str, Any]
) -> None:
    _added(world, MEMBERS, items=[{"type": "follow", "include": ["secret-*"]}])
    src = _stored(world)
    _waiting(world, src, SECRET)
    out = asyncio.run(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[SECRET], members_notified=True)
        )
    )
    assert out.confirmed == [SECRET]
    held = json.loads(world.store.states[src.source_id]["detail"])
    assert SECRET in held["follow_confirmed"]
    # The request goes to the namespace row; no channel is named there.
    assert SECRET not in world.store.states["eng-slack"]["detail"]
    assert json.loads(world.store.states["eng-slack"]["detail"])["requested_at"]


def test_a_public_source_refuses_a_g_id_to_confirm(world: _World) -> None:
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(items=[{"type": "follow", "include": ["design"]}], links=None)
        )
    )
    before = dict(world.store.states)
    refused = _refusal(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[SECRET], members_notified=True)
        )
    )
    assert "is not a channel id of this source" in refused["message"]
    assert world.store.states == before
