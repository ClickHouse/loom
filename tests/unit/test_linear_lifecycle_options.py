"""A tracker source's lifecycle options: `archived` (keep or retire archived issues),
`private_teams` (who reads the private teams' issues) and `private_teams_attested`, the
person's attestation namespace access needs; how each parses and answers, the gate they
wait for, what an add refuses before any tracker request, what it stores and audits, and
what an update may change. The handler cases run over the source registry of
test_knowledge_source_slack and the API of `tests.unit.linear_fake`."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from server.auth import reach
from server.core import request_work
from server.core.errors import BadConfigError
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceListInput,
    KnowledgeSourceProbe,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    mirrors,
    source_controls,
    source_gates,
    source_probes,
    source_sync,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from server.transport import arg_check
from tests.unit.linear_fake import FakeTracker, uid
from tests.unit.test_knowledge_source_slack import MIGRATIONS, _refusal, _World
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _group_audience
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = "lin_api_unit-test-key"
DASHBOARD_SOURCES = Path(__file__).resolve().parents[2] / "frontend/src/lib/knowledgeSources.ts"
MIRROR = "acl-0123456789abcdef01234567"
MEMBERS = {"private_teams": {"access": "members"}}
NAMESPACE = {"private_teams": {"access": "namespace"}, "private_teams_attested": True}


# ---- parsing and answers ---------------------------------------------------------------


def test_the_options_parse_and_refuse_what_they_do_not_take() -> None:
    parsed = kinds.parse_kind_options(
        "linear",
        {"archived": "retire", "private_teams": {"access": "members"}},
        prior={},
    )
    assert parsed == {"archived": "retire", "private_teams": {"access": "members"}}
    for sent in ({"archived": "drop"}, {"private_teams": {"access": "everyone"}}):
        with pytest.raises(BadConfigError) as refused:
            kinds.parse_kind_options("linear", sent, prior={})
        assert refused.value.extra["reason"] == "kind_options"


def test_the_attestation_is_stored_as_its_time_and_statement_hash_and_answered_as_a_flag() -> None:
    stored = kinds.parse_kind_options("linear", {"private_teams_attested": True}, prior={})
    attested = stored["private_teams_attested"]
    assert set(attested) == {"at", "sha256"}
    assert attested["sha256"] == sha256_text(kind.PRIVATE_TEAMS_ATTESTATION)
    assert "private_teams_attested" in kinds.PERSON_ONLY
    team = [{"type": "team", "id": "t1"}]
    src = KnowledgeSource(ORG, NS, "tracker", "linear", "s1", items=team, kind_options=stored)
    answered = kinds.entry_options(src)
    assert answered is not None and answered["private_teams_attested"] is True
    assert answered["archived"] == "keep"  # the default


def test_the_dashboard_shows_the_statement_whose_hash_is_stored() -> None:
    """Fails when the attestation the add form asks a person to tick differs from the
    statement whose SHA-256 the stored attestation holds."""
    text = DASHBOARD_SOURCES.read_text(encoding="utf-8")
    shown = re.search(r'export const PRIVATE_TEAMS_ATTESTATION =\s*"([^"]*)";', text)
    assert shown is not None, f"PRIVATE_TEAMS_ATTESTATION not found in {DASHBOARD_SOURCES.name}"
    assert shown.group(1) == kind.PRIVATE_TEAMS_ATTESTATION


def test_a_source_of_project_items_answers_none_of_the_team_options() -> None:
    """Fails when the entry of a source that reads no issues shows an option its add and
    update refuse."""
    project = [{"type": "project", "id": "p1"}]
    src = KnowledgeSource(ORG, NS, "tracker", "linear", "s1", items=project)
    answered = kinds.entry_options(src)
    assert answered is not None
    assert not {"archived", "private_teams", "private_teams_attested"} & answered.keys()


@pytest.mark.parametrize(
    ("access", "options", "reads"),
    [
        ("mirrored", MEMBERS, "members"),
        ("namespace", MEMBERS, ""),  # a members source never kept in the namespace
        ("namespace", {"private_teams": {"access": "namespace"}}, ""),  # unattested
        (
            "namespace",
            {**NAMESPACE, "private_teams_attested": {"at": "x", "sha256": "0"}},
            "namespace",
        ),
        ("namespace", {}, ""),
    ],
)
def test_who_reads_the_private_teams(access: str, options: dict[str, Any], reads: str) -> None:
    src = KnowledgeSource(ORG, NS, "tracker", "linear", "s1", access=access, kind_options=options)
    assert kind.private_reads(src) == reads


def test_archived_issues_are_kept_unless_the_source_retires_them() -> None:
    keep = KnowledgeSource(ORG, NS, "tracker", "linear", "s1")
    retire = KnowledgeSource(
        ORG, NS, "tracker", "linear", "s1", kind_options={"archived": "retire"}
    )
    assert not kind.retires_archived(keep) and kind.retires_archived(retire)


# ---- the gate ----------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["archived", "private_teams", "private_teams_attested"])
def test_each_option_waits_for_the_gate(key: str) -> None:
    items = [{"type": "team", "id": "t1"}]
    assert (
        source_gates.gate_of("linear", items, {key: "x"}, {}) == domain.LINEAR_LIFECYCLE_MIGRATION
    )


def test_the_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_linear_lifecycle_gate.sql")]
    assert names == [f"{domain.LINEAR_LIFECYCLE_MIGRATION:03d}_linear_lifecycle_gate.sql"]


# ---- add and update ----------------------------------------------------------------------


@pytest.fixture
def tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
    """The fake tracker, sign-in and mirrored sources on, the namespace's mirror, every
    process at the gate."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(mirrors, "live_mirror", _mirror)
    monkeypatch.setattr(source_sync, "store", world.store)
    world.fleet["runs"] = domain.LINEAR_LIFECYCLE_MIGRATION
    return FakeTracker().install(monkeypatch)


def _add(options: dict[str, Any], *items: dict[str, Any]) -> KnowledgeSourceAddInput:
    return KnowledgeSourceAddInput(
        org=ORG,
        namespace=NS,
        name="tracker",
        kind="linear",
        items=list(items) or [{"type": "workspace"}],
        credential=KEY,
        kind_options=options,
    )


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="tracker", **kw)


def _stored(world: _World) -> KnowledgeSource:
    return world.store.rows[(ORG, NS, "tracker")]


def test_member_access_keeps_the_source_in_the_mirror(world: _World, tracker: FakeTracker) -> None:
    tracker.team(1, "ENG")
    asyncio.run(app.handle_knowledge_source_add(_add(MEMBERS)))
    src = _stored(world)
    assert src.access == domain.MIRRORED_ACCESS and domain.linear_mirrored(src)
    assert domain.mirror_synced(src) and kind.private_reads(src) == "members"


def test_member_access_needs_sign_in_and_mirrored_sources(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert _refusal(app.handle_knowledge_source_add(_add(MEMBERS)))["reason"] == (
        "members_need_auth"
    )
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    refused = _refusal(app.handle_knowledge_source_add(_add(MEMBERS)))
    assert refused["reason"] == domain.REASON_MIRRORED_SOURCES_OFF
    assert "knowledge_mirrored_sources_enabled" in refused["message"]
    assert tracker.requests == [] and world.store.rows == {}


@pytest.mark.parametrize(
    ("auth", "mirrored", "admin", "self_service", "offered", "reason"),
    [
        (True, True, True, True, True, None),
        (False, True, True, True, False, "members_need_auth"),
        (True, False, True, True, False, domain.REASON_MIRRORED_SOURCES_OFF),
        (True, True, False, True, False, None),  # a caller who may not add sources
        (True, True, True, False, False, None),  # add answers on no one's call
    ],
)
def test_the_list_offers_member_access_where_the_add_check_takes_it(
    world: _World,
    tracker: FakeTracker,
    monkeypatch: pytest.MonkeyPatch,
    auth: bool,
    mirrored: bool,
    admin: bool,
    self_service: bool,
    offered: bool,
    reason: str | None,
) -> None:
    """Fails when `linear_private_team_members` offers member access where an add of it
    is refused, withholds it where the add takes it, or answers a caller who may not add
    sources: the dashboard shows the members choice by it."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", mirrored)
    monkeypatch.setattr(settings, "knowledge_source_self_service_enabled", self_service)

    async def is_admin(org: str, namespace: str) -> bool:
        return admin

    monkeypatch.setattr(source_controls, "is_admin", is_admin)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert listed.linear_private_team_members is offered
    if admin and self_service:
        tracker.team(1, "ENG")
        added = app.handle_knowledge_source_add(_add(MEMBERS).model_copy(update={"dry_run": True}))
        if offered:
            assert asyncio.run(added).dry_run
        else:
            refused = _refusal(added)
            assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", reason)


def test_namespace_access_and_its_attestation_go_together(
    world: _World, tracker: FakeTracker
) -> None:
    unattested = {"private_teams": {"access": "namespace"}}
    refused = _refusal(app.handle_knowledge_source_add(_add(unattested)))
    assert refused["reason"] == "private_teams_not_attested"
    assert "--private-teams-attested" in refused["message"]
    assert "the dashboard (Add a source, Private teams)" in refused["message"]
    refused = _refusal(
        app.handle_knowledge_source_add(_add({**MEMBERS, "private_teams_attested": True}))
    )
    assert refused["reason"] == "private_teams_attested"
    assert tracker.requests == [] and world.store.rows == {}


def test_an_attested_namespace_source_stores_and_audits_the_attestation(
    world: _World, tracker: FakeTracker
) -> None:
    tracker.team(1, "ENG")
    out = asyncio.run(app.handle_knowledge_source_add(_add(NAMESPACE)))
    src = _stored(world)
    assert src.access == domain.NAMESPACE_ACCESS and kind.private_reads(src) == "namespace"
    assert src.kind_options["private_teams_attested"]["sha256"] == sha256_text(
        kind.PRIVATE_TEAMS_ATTESTATION
    )
    subject = app.source_add_audit_subject(_add(NAMESPACE), out.model_dump())
    assert subject["private_teams_attestation"] == {
        "sha256": sha256_text(kind.PRIVATE_TEAMS_ATTESTATION)
    }


def _add_row(body: KnowledgeSourceAddInput) -> tuple[Any, dict[str, Any]]:
    """An add's answer and its audit row's subject, which the transport's dump of the
    answer builds the same."""
    out = asyncio.run(app.handle_knowledge_source_add(body))
    subject = app.source_add_audit_subject(body, out.model_dump())
    assert app.source_add_audit_subject(body, arg_check.served(out)[1]) == subject
    return out, subject


def _update_row(body: KnowledgeSourceUpdateInput) -> tuple[Any, dict[str, Any]]:
    """An update's answer and its audit row's subject, which the transport's dump of the
    answer builds the same."""
    out = asyncio.run(app.handle_knowledge_source_update(body))
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert app.source_update_audit_subject(body, arg_check.served(out)[1]) == subject
    return out, subject


def test_the_audit_rows_of_a_source_with_member_access_name_each_team_item_by_its_type(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit rows of the add of a tracker source with member access, of a dry run of
    it and of its updates name each team item by its type, a public team's included. So
    does the row of an update that leaves the source with project items alone, for the
    team items it removes; that row names the project item as the answer does. The row
    of a later update that names a team again, and of one that replaces a held team
    item, names each team item by its type."""
    eng = tracker.team(1, "ENG")
    ops = tracker.team(2, "OPS", visibility="private")
    sec = tracker.team(3, "SEC", visibility="private")
    by_type = {"type": "team"}
    held = [{"type": "team", "id": eng}, {"type": "team", "key": "OPS", "include": ["issues"]}]
    body = _add(MEMBERS, *held)
    for sent in (body.model_copy(update={"dry_run": True}), body):
        out, subject = _add_row(sent)
        assert [i["id"] for i in out.items] == [eng, ops]
        assert (subject["items"], subject["dry_run"]) == ([by_type, by_type], sent.dry_run)
        assert eng not in json.dumps(subject) and ops not in json.dumps(subject)

    out, subject = _update_row(_update(add_items=[{"type": "team", "id": sec}]))
    assert out.added == [{"type": "team", "id": sec}]
    assert (subject["added"], subject["removed"]) == ([by_type], [])
    assert sec not in json.dumps(subject)
    out, subject = _update_row(_update(remove_items=[{"type": "team", "id": ops}]))
    assert out.removed[0]["id"] == ops
    assert (subject["added"], subject["removed"]) == ([], [by_type])
    assert ops not in json.dumps(subject)

    async def _probe(*a: Any, **kw: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=1)  # the project is there

    monkeypatch.setattr(source_probes, "probe", _probe)
    project = {"type": "project", "id": "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"}
    left = [{"type": "team", "id": eng}, {"type": "team", "id": sec}]
    out, subject = _update_row(_update(add_items=[project], remove_items=left))
    assert out.kind_options.private_teams is None
    assert [i["id"] for i in out.removed] == [eng, sec]
    assert (subject["added"], subject["removed"]) == ([project], [by_type, by_type])
    assert eng not in json.dumps(subject) and sec not in json.dumps(subject)
    assert _stored(world).access == domain.MIRRORED_ACCESS
    assert _stored(world).kind_options["private_teams"] == {"access": "members"}

    again = {"type": "team", "id": ops}
    out, subject = _update_row(_update(add_items=[again], remove_items=[project]))
    assert (subject["added"], subject["removed"]) == ([by_type], [project])
    assert ops not in json.dumps(subject)
    out, subject = _update_row(_update(add_items=[{**again, "include": ["issues"]}]))
    assert (subject["added"], subject["removed"]) == ([by_type], [by_type])
    assert ops not in json.dumps(subject)


@pytest.mark.parametrize("options", [{}, NAMESPACE], ids=["no_option", "attested"])
def test_the_audit_row_of_a_source_every_reader_reads_names_each_team_item_as_answered(
    world: _World, tracker: FakeTracker, options: dict[str, Any]
) -> None:
    """The audit rows of the add and of an update of a tracker source the whole namespace
    reads, with or without the attested option, name each team item as the answer does."""
    eng, ops, sec = (tracker.team(n, key) for n, key in enumerate(("ENG", "OPS", "SEC"), 1))
    held = [{"type": "team", "id": eng}, {"type": "team", "key": "OPS", "include": ["issues"]}]
    out, subject = _add_row(_add(options, *held))
    assert [i["id"] for i in out.items] == [eng, ops]
    assert subject["items"] == out.items
    out, subject = _update_row(_update(add_items=[{"type": "team", "id": sec}]))
    assert out.added == [{"type": "team", "id": sec}]
    assert (subject["added"], subject["removed"]) == (out.added, [])


def _narrowed_row(
    body: KnowledgeSourceUpdateInput, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, bool, dict[str, Any], Any]:
    """An update narrowed to an audience that reads the namespace: its answer, whether it
    marked its request, its audit row's subject and the source's entry on a list for the
    same audience."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def run() -> tuple[Any, bool, dict[str, Any], Any]:
        with request_work.bind(request_work.RequestWork()), reach.bound(audience):
            out = await app.handle_knowledge_source_update(body)
            marked = request_work.mirror_marked()
            subject = app.source_update_audit_subject(body, out.model_dump())
            listed = await app.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
        return out, marked, subject, next(s for s in listed.sources if s.name == "tracker")

    return asyncio.run(run())


def test_an_update_narrowed_to_an_audience_answers_no_team_item_of_a_source_with_member_access(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update of a tracker source with member access, narrowed to an audience, answers
    no team item in `items`, `added` or `removed`, as a list answers that audience none,
    and its audit row names none. It is stored as sent and marks no request. Its project
    item is answered and named whole. An update that is not narrowed answers each team
    item."""
    eng = tracker.team(1, "ENG")
    ops = tracker.team(2, "OPS", visibility="private")
    sec = tracker.team(3, "SEC", visibility="private")
    held = [{"type": "team", "id": eng}, {"type": "team", "key": "OPS", "include": ["issues"]}]
    asyncio.run(app.handle_knowledge_source_add(_add(MEMBERS, *held)))

    added = _update(add_items=[{"type": "team", "id": sec}])
    out, marked, subject, listed = _narrowed_row(added, monkeypatch)
    assert (out.items, out.added, out.removed) == ([], [], [])
    assert out.items == listed.items and marked is False
    assert subject == {
        "org": ORG,
        "namespace": NS,
        "name": "tracker",
        "added": [],
        "removed": [],
        "include": None,
        "mine_decisions": None,
    }
    assert not any(team in out.model_dump_json() for team in (eng, ops, sec))
    assert [i["id"] for i in _stored(world).items] == [eng, ops, sec]

    removed = _update(remove_items=[{"type": "team", "id": ops}])
    out, _, subject, _ = _narrowed_row(removed, monkeypatch)
    assert (out.items, out.added, out.removed) == ([], [], [])
    assert (subject["added"], subject["removed"]) == ([], [])
    assert [i["id"] for i in _stored(world).items] == [eng, sec]

    out, _, _, listed = _narrowed_row(_update(rate_budget={"declared_rps": 0.5}), monkeypatch)
    assert out.items == listed.items == []

    sent_again = _update(add_items=[{"type": "team", "id": eng}])
    out, _, _, _ = _narrowed_row(sent_again, monkeypatch)
    assert (out.items, out.added, out.removed) == ([], [], [])
    assert _stored(world).items == [{"type": "team", "id": eng}, {"type": "team", "id": sec}]

    replaced = {"type": "team", "id": eng, "include": ["issues"]}
    out, _, subject, _ = _narrowed_row(_update(add_items=[replaced]), monkeypatch)
    assert (out.items, out.added, out.removed) == ([], [], [])
    assert (subject["added"], subject["removed"]) == ([], [])
    assert _stored(world).items == [{"type": "team", "id": sec}, replaced]

    async def _probe(*a: Any, **kw: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=1)  # the project is there

    monkeypatch.setattr(source_probes, "probe", _probe)
    project = {"type": "project", "id": "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"}
    left = [{"type": "team", "id": eng}, {"type": "team", "id": sec}]
    swapped = _update(add_items=[project], remove_items=left)
    out, _, subject, listed = _narrowed_row(swapped, monkeypatch)
    assert (out.items, out.added, out.removed) == ([project], [project], [])
    assert listed.items == [project]
    assert (subject["added"], subject["removed"]) == ([project], [])
    assert _stored(world).items == [project]

    again = {"type": "team", "id": eng}
    back = _update(add_items=[again], remove_items=[project])
    out, _, subject, _ = _narrowed_row(back, monkeypatch)
    assert (out.items, out.added, out.removed) == ([], [], [project])
    assert (subject["added"], subject["removed"]) == ([], [project])
    assert _stored(world).items == [again]

    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[replaced])))
    assert out.added == out.items == [replaced]
    assert out.removed == [again]


@pytest.mark.parametrize("options", [{}, NAMESPACE], ids=["no_option", "attested"])
def test_an_update_narrowed_to_an_audience_answers_the_team_items_no_turn_has_listed_of_a_source_every_reader_reads(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    """An update narrowed to an audience answers whole the team items no turn has listed
    of a tracker source the whole namespace reads, with or without the attested option,
    as a list answers them to that audience."""
    eng, ops, sec = (tracker.team(n, key) for n, key in enumerate(("ENG", "OPS", "SEC"), 1))
    held = [{"type": "team", "id": eng}, {"type": "team", "key": "OPS", "include": ["issues"]}]
    asyncio.run(app.handle_knowledge_source_add(_add(options, *held)))
    added = _update(add_items=[{"type": "team", "id": sec}])
    out, _, _, listed = _narrowed_row(added, monkeypatch)
    assert out.added == [{"type": "team", "id": sec}]
    assert [i["id"] for i in out.items] == [eng, ops, sec]
    assert out.items == listed.items
    removed = _update(remove_items=[{"type": "team", "id": ops}])
    out, _, _, _ = _narrowed_row(removed, monkeypatch)
    assert out.removed == [{"type": "team", "id": ops, "include": ["issues"]}]


def _two_issues(tracker: FakeTracker, team: str, first: int) -> list[str]:
    """Two issues of `team`, numbered from `first`: the lines a probe samples of them,
    the one changed last first."""
    key = tracker.teams[team]["key"]
    for n in (first, first + 1):
        tracker.issue(n, team, updated=n, title=f"made-up title {n}")
    return [f"{key}-{n} made-up title {n}" for n in (first + 1, first)]


def test_an_update_narrowed_to_an_audience_answers_an_empty_probe_of_a_tracker_source_with_member_access(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update of a tracker source with member access, narrowed to an audience, answers
    an empty probe beside no team item, as a list answers that audience none: of a public
    team it adds, of that team sent again, of a private team and of the workspace that
    replaces the teams. Each is stored as sent. An update that is not narrowed answers
    what its probe found."""
    eng, pub, web = (tracker.team(n, key) for n, key in enumerate(("ENG", "PUB", "WEB"), 1))
    ops = tracker.team(4, "OPS", visibility="private")
    _two_issues(tracker, pub, 41)
    lines = _two_issues(tracker, web, 51)
    asyncio.run(app.handle_knowledge_source_add(_add(MEMBERS, {"type": "team", "id": eng})))
    empty = KnowledgeSourceProbe()

    public = _update(add_items=[{"type": "team", "id": pub}])
    out, _, _, listed = _narrowed_row(public, monkeypatch)
    assert out.probe == empty
    assert (out.items, out.added) == ([], []) and listed.items == []
    assert [i["id"] for i in _stored(world).items] == [eng, pub]
    out, _, _, _ = _narrowed_row(public, monkeypatch)  # held as sent: nothing is probed
    assert out.probe == empty
    private = _update(add_items=[{"type": "team", "id": ops}])
    out, _, _, _ = _narrowed_row(private, monkeypatch)
    assert out.probe == empty
    assert [i["id"] for i in _stored(world).items] == [eng, pub, ops]

    out = asyncio.run(
        app.handle_knowledge_source_update(_update(add_items=[{"type": "team", "id": web}]))
    )
    assert (out.probe.documents, out.probe.sample, out.probe.checked) == (2, lines, 1)

    held = [{"type": "team", "id": team} for team in (eng, pub, ops, web)]
    workspace = _update(add_items=[{"type": "workspace"}], remove_items=held)
    out, _, _, listed = _narrowed_row(workspace, monkeypatch)
    assert out.probe == empty
    assert out.items == out.added == listed.items == [{"type": "workspace"}]
    assert _stored(world).items == [{"type": "workspace"}]


@pytest.mark.parametrize("options", [{}, NAMESPACE], ids=["no_option", "attested"])
def test_an_update_narrowed_to_an_audience_answers_the_probe_of_a_tracker_source_its_namespace_reads(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    """An update narrowed to an audience answers what its probe found of a tracker source
    the whole namespace reads, with or without the attested option: that audience reads
    the source's copies, and its list holds the team item."""
    eng, pub = tracker.team(1, "ENG"), tracker.team(2, "PUB")
    lines = _two_issues(tracker, pub, 41)
    asyncio.run(app.handle_knowledge_source_add(_add(options, {"type": "team", "id": eng})))
    added = _update(add_items=[{"type": "team", "id": pub}])
    out, _, _, listed = _narrowed_row(added, monkeypatch)
    assert (out.probe.documents, out.probe.sample, out.probe.checked) == (2, lines, 1)
    assert out.added == [{"type": "team", "id": pub}]
    assert [i["id"] for i in listed.items] == [eng, pub]


def test_a_refusal_of_an_update_narrowed_to_an_audience_names_no_team_the_call_did_not_send(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refusal of an update narrowed to an audience lists the items the
    source holds: each refusal raised after the stored source is read names no held team
    the call did not send, by its id or by its key, and stores nothing."""
    eng = tracker.team(1, "ENG")
    ops = tracker.team(2, "OPS", visibility="private")
    sec = tracker.team(3, "SEC", visibility="private")
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(MEMBERS, {"type": "team", "id": eng}, {"type": "team", "id": ops})
        )
    )
    held = list(_stored(world).items)
    project = {"type": "project", "id": "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"}

    def team(team_id: str) -> dict[str, Any]:
        return {"type": "team", "id": team_id}

    refused = [
        (_update(remove_items=[team(sec)]), "not an item of the source"),
        (_update(add_items=[project]), "projects or teams, not both"),
        (_update(add_items=[{"type": "workspace"}]), "remove the team items"),
        (_update(remove_items=[team(eng), team(ops)]), "removes every item"),
        (_update(remove_items=[team(eng), team(sec), team(uid(1))]), "more items than the source"),
        (_update(add_items=[team(uid(n)) for n in range(1, 100)]), "at most 100 team items"),
        (_update(add_items=[team(sec)], remove_items=[team(sec)]), "both added and removed"),
    ]
    for body, said in refused:
        with _group_audience(monkeypatch):
            detail = _refusal(app.handle_knowledge_source_update(body))
        assert said in detail["message"], detail
        sent = body.model_dump_json()
        unsent = [name for name in (eng, ops, "ENG", "OPS") if name not in sent]
        assert not any(name in json.dumps(detail) for name in unsent), detail
        assert _stored(world).items == held


def test_a_source_of_projects_takes_no_lifecycle_option(
    world: _World, tracker: FakeTracker
) -> None:
    project = {"type": "project", "id": "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"}
    for options in ({"archived": "retire"}, MEMBERS):
        refused = _refusal(app.handle_knowledge_source_add(_add(options, project)))
        assert refused["reason"] == "kind_options"
        assert "team or workspace items" in refused["message"]


def test_an_update_whose_items_read_no_team_takes_no_lifecycle_option(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update that replaces the workspace with a project stores the archive
    choice on a source that reads no team: the options are checked on the items the
    update leaves, not on those the source held."""
    tracker.team(1, "ENG")
    asyncio.run(app.handle_knowledge_source_add(_add({})))

    async def _probe(*a: Any, **kw: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=1)  # the project is there

    monkeypatch.setattr(source_probes, "probe", _probe)
    project = {"type": "project", "id": "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"}
    sent = _update(
        add_items=[project],
        remove_items=[{"type": "workspace"}],
        kind_options={"archived": "retire"},
    )
    refused = _refusal(app.handle_knowledge_source_update(sent))
    assert refused["reason"] == "kind_options"
    assert "team or workspace items" in refused["message"]
    src = _stored(world)
    assert src.items == [{"type": "workspace"}] and not kind.retires_archived(src)


def test_an_update_sets_the_archive_choice_and_never_the_access(
    world: _World, tracker: FakeTracker
) -> None:
    tracker.team(1, "ENG")
    asyncio.run(app.handle_knowledge_source_add(_add({})))
    asyncio.run(app.handle_knowledge_source_update(_update(kind_options={"archived": "retire"})))
    assert kind.retires_archived(_stored(world))
    refused = _refusal(app.handle_knowledge_source_update(_update(kind_options=MEMBERS)))
    assert (refused["reason"], refused["message"]) == (
        "access_fixed",
        "private_teams: set when the source is added; add a new source to change it",
    )
    refused = _refusal(
        app.handle_knowledge_source_update(_update(kind_options={"private_teams_attested": True}))
    )
    assert (refused["reason"], refused["message"]) == ("access_fixed", kind.WITHDRAW_HINT)


def test_an_update_of_the_archive_choice_waits_for_the_gate(
    world: _World, tracker: FakeTracker
) -> None:
    tracker.team(1, "ENG")
    asyncio.run(app.handle_knowledge_source_add(_add({})))
    world.fleet.update(ready=False, runs=domain.LINEAR_LIFECYCLE_MIGRATION - 1)
    refused = _refusal(
        app.handle_knowledge_source_update(_update(kind_options={"archived": "retire"}))
    )
    assert refused["code"] == "OVERLOADED"
    assert domain.LINEAR_LIFECYCLE_MIGRATION in world.fleet["asked"]
    assert not kind.retires_archived(_stored(world))


@pytest.mark.parametrize("sent", [False, True])
def test_an_update_never_changes_a_stored_attestation(
    world: _World, tracker: FakeTracker, sent: bool
) -> None:
    tracker.team(1, "ENG")
    asyncio.run(app.handle_knowledge_source_add(_add(NAMESPACE)))
    stored = _stored(world).kind_options["private_teams_attested"]
    refused = _refusal(
        app.handle_knowledge_source_update(_update(kind_options={"private_teams_attested": sent}))
    )
    assert (refused["reason"], refused["message"]) == ("access_fixed", kind.WITHDRAW_HINT)
    assert _stored(world).kind_options["private_teams_attested"] == stored


# ---- the transport -----------------------------------------------------------------------


def _posted(monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]) -> Any:
    """`knowledge.source.add` over HTTP with `options` as its `kind_options`, sign-in off."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.http as http

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    served = FastAPI()
    http.attach(served)
    body = _add({}).model_dump(mode="json", exclude_none=True) | {"kind_options": options}
    return TestClient(served, raise_server_exceptions=False).post(
        "/v1/knowledge.source.add", json=body
    )


def test_the_transport_takes_the_options_the_wire_model_names(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = _posted(monkeypatch, {"private_teams": {"access": "members"}, "archived": "retire"})
    # Past the transport: the handler's own refusal, as sign-in is off here.
    detail = answer.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "members_need_auth"), detail


@pytest.mark.parametrize(
    ("options", "where"),
    [
        ({"archived": "later"}, ["kind_options", "archived"]),
        ({"private_teams": {"access": "all"}}, ["kind_options", "private_teams", "access"]),
    ],
)
def test_the_transport_refuses_a_value_the_wire_model_does_not_take(
    world: _World,
    tracker: FakeTracker,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    where: list[str],
) -> None:
    answer = _posted(monkeypatch, options)
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [e["loc"] for e in detail["errors"]] == [where]
    assert tracker.requests == [] and world.store.rows == {}
