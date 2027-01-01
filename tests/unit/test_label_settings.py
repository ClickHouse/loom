"""A namespace's label settings on `namespace.register` and `collection.settings_set`: a
change of the default label or of the bots it works for is an org admin's, answers a dry
run with its counts and one `preview_sha256` first, and is stored only when the value sent
back still holds; the other three settings are the namespace admin's and need no value.
Every refused value writes nothing, and MCP refuses every label field."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines, namespace_labels, reach, sharing
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import governance_fields, label_scope
from server.core.ch import (
    own_write_reads,
    sequential_reads_active,
    statement_timeout,
    statement_timeout_var,
)
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import Removal
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_attribution import AttributionPreview
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.api.models_labels import ADMINS_NAMED_MAX, LABEL_FIELDS, PERSONS_JUDGED_MAX
from server.identity.app import attribution_settings, label_settings, namespace_lifecycle
from server.identity.app import namespace as register
from server.identity.domain import settings_preview, widening
from server.observability import degradations
from server.operations.base import Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.principals import acting_as, principal

ROOT = Path(__file__).resolve().parents[2]
ORG = "acme"
ADMIN = "root@example.com"
OWNER = "owner@example.com"


@dataclass
class Labels:
    """The label settings store, the gate's answers and the grants a change reads."""

    stored: dict[str, NamespaceLabelFacts] = field(default_factory=dict)
    puts: list[tuple[str, str, NamespaceLabelFacts]] = field(default_factory=list)
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    readable: set[str] = field(default_factory=lambda: {"k", "m"})
    unverified: set[str] = field(default_factory=set)
    # what the gate admits the caller's request to (`namespace_labels.holds`)
    held: set[str] = field(default_factory=lambda: {"k", "m"})
    org_admin: bool = True
    fleet: bool = True
    bots: dict[str, str] = field(default_factory=lambda: {"x": ORG, "y": "other"})
    grants: dict[str, dict[str, str]] = field(default_factory=dict)
    members: dict[str, list[str]] = field(default_factory=dict)
    # what each principal reads, by its audience's wire name
    reach: dict[str, set[str]] = field(default_factory=dict)
    removals: list[Removal] = field(default_factory=list)
    incarnations: dict[str, int] = field(default_factory=dict)
    # the collections with a grant of their own to everyone in the org, and to the public
    everyone: set[str] = field(default_factory=set)
    public: set[str] = field(default_factory=set)
    group_roles: dict[tuple[str, str], Role] = field(default_factory=dict)
    # the reach reads a dry run made: each principal's, and the caller's gate checks
    reach_reads: int = 0


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Iterator[Labels]:
    w = Labels()

    async def stored_settings(org: str, ns: str) -> NamespaceLabelFacts:
        return w.stored.get(ns, NamespaceLabelFacts())

    async def settings_of(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: w.stored.get(n, NamespaceLabelFacts()) for n in names}

    async def put_settings(
        org: str, ns: str, new: NamespaceLabelFacts, *, set_by: str = ""
    ) -> None:
        w.puts.append((ns, set_by, new))
        w.stored[ns] = new

    async def entries_of(org: str, targets: Any) -> tuple[Removal, ...]:
        return tuple(r for r in w.removals if r.target in set(targets))

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives(
            incarnations=w.incarnations,
            everyone_direct=frozenset(w.everyone),
            public_direct=frozenset(w.public),
            default_label={n: f.default_label for n, f in w.stored.items()},
            working_for=frozenset(n for n, f in w.stored.items() if f.working_for),
        )

    real_fleet = machines.fleet_at

    async def fleet_at(ch: Any, migration: int) -> bool:
        if migration == label_scope.LABEL_READER_MIGRATION:
            return w.fleet
        return await real_fleet(ch, migration)

    async def get_bot(name: str, **_: Any) -> dict[str, Any] | None:
        return {"name": name, "org": w.bots[name]} if name in w.bots else None

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return None if ns in w.unverified else ns in w.readable

    async def granted_role(org: str, subject: str, ns: str) -> Role | None:
        return w.group_roles.get((subject, ns))

    async def members_by_group(org: str, groups: Any) -> dict[str, list[str]]:
        return {g: w.members.get(g, []) for g in groups if g.startswith("group:")}

    async def lineage_grants(org: str, names: list[str], **_: Any) -> list[tuple[str, str, int]]:
        return [
            (ns, subject, grant_rank(role))
            for ns in names
            for subject, role in w.grants.get(ns, {}).items()
        ]

    async def audience_namespaces(org: str, audience: reach.Audience) -> frozenset[str]:
        w.reach_reads += 1
        return frozenset(w.reach.get(audience.wire(), set()))

    async def holds(auth: Any, org: str, names: Any) -> bool:
        w.reach_reads += 1
        return set(names) <= w.held

    async def emit(event: str, **kw: Any) -> str:
        w.events.append((event, kw["subject"]))
        return ""

    monkeypatch.setattr(namespace_labels, "stored_settings", stored_settings)
    monkeypatch.setattr(namespace_labels, "settings_of", settings_of)
    monkeypatch.setattr(namespace_labels, "put_settings", put_settings)
    monkeypatch.setattr(namespace_labels, "entries_of", entries_of)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(machines, "get", get_bot)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: w.org_admin)
    monkeypatch.setattr(sharing, "granted_role", granted_role)
    monkeypatch.setattr(sharing, "members_by_group", members_by_group)
    monkeypatch.setattr(label_settings.grants_repo, "lineage_grants", lineage_grants)
    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    monkeypatch.setattr(namespace_labels, "holds", holds)
    monkeypatch.setattr(label_settings.audit, "emit", emit)
    with acting_as(principal(subject=ADMIN, service_account=False)):
        yield w


def _change(**fields: Any) -> CollectionSettingsSetInput:
    return CollectionSettingsSetInput(org=ORG, namespace="t", **fields)


async def _plan(**fields: Any) -> label_settings.Plan | None:
    collection = fields.pop("collection", False)
    return await label_settings.plan(_change(**fields), None, collection=collection)


# -- admission ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["absent", "secret", "code-acme~derived"])
async def test_a_namespace_the_caller_cannot_read_is_refused_in_one_set_of_words(
    labels: Labels, name: str
) -> None:
    """Absent, unreadable and reserved names answer alike, so the refusal confirms no
    namespace exists."""
    with pytest.raises(ValidationError) as refused:
        await _plan(default_label=[name], dry_run=True)
    assert refused.value.extra["reason"] == "label_namespace_unreadable"
    assert str(refused.value) == (
        f"default_label names {name!r}, which is not a namespace you can read"
    )


@pytest.mark.parametrize("name", ["code-acme~derived", f"acl-{'0' * 24}", f"crs-{'0' * 24}"])
async def test_the_gate_reads_a_reserved_name_as_no_namespace_the_caller_reads(name: str) -> None:
    """The validation asks `row_reach` of every name a change adds, a reserved one too: the
    gate refuses a shadow's, a mirror's and a code store's name to every caller."""
    assert await authz.row_reach(ORG, name) is False


async def test_the_namespace_itself_is_refused(labels: Labels) -> None:
    with pytest.raises(ValidationError) as refused:
        await _plan(default_label=["t"], dry_run=True)
    assert refused.value.extra["reason"] == "label_namespace_unreadable"


async def test_a_reach_that_could_not_be_checked_refuses_with_a_retry(labels: Labels) -> None:
    """A grant read that failed is named as such, never as the org's label state."""
    labels.unverified = {"k"}
    with pytest.raises(BackendUnavailableError) as refused:
        await _plan(default_label=["k"], dry_run=True)
    assert not isinstance(refused.value, namespace_labels.LabelStateUnavailable)
    assert refused.value.extra["reason"] == "label_reach_unread"
    assert refused.value.extra["retry_after_s"] == 5


async def test_repeated_names_are_stored_once_and_sorted(labels: Labels) -> None:
    plan = await _plan(default_label=["m", "k", "m"], dry_run=True)
    assert plan is not None and plan.new.default_label == ("k", "m")


def test_more_than_sixteen_names_are_refused_by_the_model() -> None:
    with pytest.raises(ValueError, match="at most 16"):
        _change(default_label=[f"n{i}" for i in range(17)])


async def test_working_for_needs_a_default_label(labels: Labels) -> None:
    with pytest.raises(ValidationError) as refused:
        await _plan(working_for=["x"], dry_run=True)
    assert refused.value.extra["reason"] == "working_for_needs_default_label"


@pytest.mark.parametrize("bot", ["nobody", "y"])
async def test_working_for_names_an_active_bot_of_the_org(labels: Labels, bot: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await _plan(default_label=["k"], working_for=[bot], dry_run=True)
    assert refused.value.extra["reason"] == "working_for_unknown_bot"


async def test_a_group_may_declassify_on_a_collection_it_reads_only(labels: Labels) -> None:
    with pytest.raises(ValidationError) as refused:
        await _plan(declassify_role="group:eng")
    assert refused.value.extra["reason"] == "declassify_group_collection_only"
    assert "collections only" in str(refused.value)

    with pytest.raises(ValidationError) as refused:
        await _plan(declassify_role="group:eng", collection=True)
    assert refused.value.extra["reason"] == "declassify_group_without_grant"

    labels.group_roles[("group:eng", "t")] = Role.VIEWER
    plan = await _plan(declassify_role="group:eng", collection=True)
    assert plan is not None and plan.changed == {"declassify_role"} and not plan.labels_hash


@pytest.mark.parametrize("fields", [{"default_label": ["m"]}, {"working_for": []}])
async def test_a_namespace_admin_who_is_no_org_admin_may_not_change_the_label(
    labels: Labels, fields: dict[str, Any]
) -> None:
    labels.org_admin = False
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k",), working_for=("x",))
    with pytest.raises(AuthInsufficientError) as refused:
        await _plan(**fields, dry_run=True)
    assert refused.value.status_code == 403


async def test_a_namespace_admin_sets_the_other_three(labels: Labels) -> None:
    labels.org_admin = False
    plan = await _plan(declassify_review=True, label_person_writes=True)
    assert plan is not None and plan.changed == {"declassify_review", "label_person_writes"}
    assert plan.preview("") is None


@pytest.mark.parametrize("dry_run", [True, False])
async def test_an_older_build_in_the_fleet_refuses_any_change(
    labels: Labels, dry_run: bool
) -> None:
    labels.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await _plan(declassify_review=True, dry_run=dry_run)
    assert refused.value.extra == {"reason": "rollout_incomplete", "retry_after_s": 30}


async def test_a_resave_of_the_stored_values_needs_nothing(labels: Labels) -> None:
    labels.fleet = labels.org_admin = False
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k",))
    plan = await _plan(default_label=["k"], declassify_role="admin")
    assert plan is not None and not plan.changed and not plan.labels_hash
    assert await _plan() is None


# -- the dry run's counts and hash -------------------------------------------------------


def _team(labels: Labels) -> None:
    """`t`'s grants: its admin ada (reads `k`), bo (reads nothing else), the group eng whose
    members cy and dee read nothing else, and everyone. The caller is an org admin."""
    labels.grants["t"] = {
        "ada@example.com": "admin",
        "bo@example.com": "admin",
        "group:eng": "viewer",
        "everyone": "viewer",
    }
    labels.members["group:eng"] = ["cy@example.com", "dee@example.com", "bo@example.com"]
    labels.reach = {
        "user:ada@example.com": {"t", "k"},
        "user:bo@example.com": {"t"},
        "user:cy@example.com": {"t"},
        "user:dee@example.com": {"t", "k"},
        "group:eng": {"t"},
        "everyone": {"t", "k"},
    }


async def test_the_dry_run_counts_who_loses_reach(labels: Labels) -> None:
    _team(labels)
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    preview = plan.preview("v")
    assert preview is not None
    assert preview.model_dump() == {
        "grant_holders": 4,
        "persons_judged": 4,
        "persons_losing": 2,
        "groups_losing": 1,
        "rows_withheld": 0,
        "admins_losing": ["bo@example.com"],
        "admins_losing_total": 1,
        "caller_keeps": True,
        "working_for_rows": None,
        "working_for_rows_not_by_named_bots": None,
        "working_for_delegators_without_grant": None,
        "working_for_delegators_capped": False,
        "preview_sha256": "v",
    }


async def test_a_bot_or_an_agent_granted_here_is_no_grant_holder(labels: Labels) -> None:
    """A namespace shared with a bot or an agent counts only its people, whatever group
    the bot is a member of."""
    labels.grants["t"] = {
        "sa:acme:triage": "writer",
        "agent:planner": "viewer",
        "group:eng": "viewer",
        "ada@example.com": "viewer",
    }
    labels.members["group:eng"] = ["sa:indexer", "cy@example.com"]
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    assert (plan.counts["grant_holders"], plan.counts["persons_losing"]) == (2, 2)
    # each person and the group read once, no bot or agent
    assert labels.reach_reads == 3


async def test_past_the_most_judged_the_caller_and_admins_are_judged_first(
    labels: Labels,
) -> None:
    """A group of many members costs a bounded dry run: at most `PERSONS_JUDGED_MAX`
    people are read one by one, the caller and the admins first, and the group is still
    judged whole."""
    most = PERSONS_JUDGED_MAX
    labels.grants["t"] = {
        ADMIN: "viewer",
        "zed@example.com": "admin",
        "group:all": "viewer",
    }
    labels.members["group:all"] = [f"p{i:04}@example.com" for i in range(most + 50)]
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    counts = plan.counts
    assert (counts["grant_holders"], counts["persons_judged"]) == (most + 52, most)
    assert (counts["persons_losing"], counts["groups_losing"]) == (most - 1, 1)
    assert counts["admins_losing"] == ["zed@example.com"] and counts["caller_keeps"]
    # the caller by the gate, then the others and the group by their reach
    assert labels.reach_reads == 2 + most


async def test_the_named_admins_stop_at_twenty_with_the_total(labels: Labels) -> None:
    labels.grants["t"] = {f"a{i:02}@example.com": "admin" for i in range(25)}
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    preview = plan.preview("")
    assert preview is not None and preview.admins_losing_total == 25
    assert preview.admins_losing == [f"a{i:02}@example.com" for i in range(20)]


def test_the_texts_that_name_a_dry_runs_bounds_say_the_servers() -> None:
    """The architecture page, the CLI help and the dashboard's types name the two bounds;
    none of them reads the constants."""
    from loom import cli_namespace

    def said(path: str) -> str:
        return " ".join((ROOT / path).read_text(encoding="utf-8").split())

    page, types = said("docs/architecture/labels.md"), said("frontend/src/api/admin.ts")
    assert f"at most {PERSONS_JUDGED_MAX} are (`persons_judged`)" in page
    assert f"at most {ADMINS_NAMED_MAX} by subject" in page
    assert f"then admins, at most {PERSONS_JUDGED_MAX}." in types
    assert f"its administration, at most {ADMINS_NAMED_MAX}." in types
    assert f"past {PERSONS_JUDGED_MAX} people" in " ".join(cli_namespace._SET_DOC.split())


async def test_a_caller_the_gate_no_longer_admits_loses_reach_and_administration(
    labels: Labels,
) -> None:
    """The caller is judged by the gate's check of its request, under the rule every
    other grant holder is: it held the stored label and does not hold the new one."""
    labels.stored["t"] = NamespaceLabelFacts(default_label=("m",))
    labels.held = {"m"}
    labels.grants["t"] = {ADMIN: "admin"}
    plan = await _plan(default_label=["k", "m"], dry_run=True)
    assert plan is not None and plan.counts["caller_keeps"] is False
    assert (plan.counts["persons_losing"], plan.counts["admins_losing"]) == (1, [ADMIN])


async def test_a_caller_who_never_held_the_stored_label_loses_nothing(labels: Labels) -> None:
    labels.stored["t"] = NamespaceLabelFacts(default_label=("m",))
    labels.readable = labels.held = {"k"}
    labels.grants["t"] = {ADMIN: "admin"}
    plan = await _plan(default_label=["k", "m"], dry_run=True)
    assert plan is not None and plan.counts["caller_keeps"] is True
    assert (plan.counts["persons_losing"], plan.counts["admins_losing"]) == (0, [])


@pytest.mark.parametrize(
    "fields", [{"working_for": ["x"]}, {"default_label": []}, {"default_label": ["k"]}]
)
async def test_a_change_that_adds_no_label_namespace_reads_no_reach(
    labels: Labels, tallies: Tallies, fields: dict[str, Any]
) -> None:
    """Only a namespace added to the label takes reach away, so a change of the bots or a
    namespace taken out counts nobody losing without asking what anyone reads."""
    _team(labels)
    labels.grants["t"][ADMIN] = "admin"
    labels.held = set()
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k", "m"))
    plan = await _plan(**fields, dry_run=True)
    assert plan is not None and plan.labels_hash
    assert labels.reach_reads == 0
    assert plan.counts["grant_holders"] == 5
    assert (plan.counts["persons_losing"], plan.counts["groups_losing"]) == (0, 0)
    assert plan.counts["caller_keeps"] is True


async def test_a_namespace_registered_by_the_call_counts_its_caller_alone(
    labels: Labels,
) -> None:
    plan = await label_settings.plan(
        _change(default_label=["k"], dry_run=True),
        None,
        collection=False,
        caller=ADMIN,
        fresh=True,
    )
    assert plan is not None and plan.counts["grant_holders"] == 1
    assert plan.counts["caller_keeps"] is True


async def test_a_namespace_taken_out_counts_the_rows_it_withholds(labels: Labels) -> None:
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k", "m"))
    labels.incarnations["k"] = 2
    labels.removals = [
        Removal("t", "k", 2, "default_label", est_rows=340),
        Removal("t", "k", 1, "default_label", est_rows=9, cleared=True),
        Removal("t", "m", 0, "default_label", est_rows=5),
        Removal("u", "k", 2, "default_label", est_rows=7),
    ]
    plan = await _plan(default_label=["m"], dry_run=True)
    assert plan is not None and plan.counts["rows_withheld"] == 340
    assert plan.labels_hash == widening.decision_hash(
        {"org": ORG, "namespace": "t", "default_label": ["m"], "working_for": []},
        grants=[],
        labels={"default_label": ["k", "m"], "working_for": []},
        removals=[("k#2", "default_label")],
    )


async def test_making_a_namespace_a_working_one_counts_what_the_public_reach_lapses(
    labels: Labels, tallies: Tallies
) -> None:
    """Fails when the dry run of `working_for` reads the default label alone: `t` made a
    working namespace whose default label the public reaches whole is reached by the
    public, so its `everyone` entries lapse."""
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k",))
    labels.everyone, labels.public = {"e"}, {"k"}
    labels.removals = [Removal("t", "e", 0, "everyone", est_rows=12)]
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None and plan.counts["rows_withheld"] == 12
    labels.public = set()
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None and plan.counts["rows_withheld"] == 0


async def test_the_hash_ignores_counts_and_follows_grants_and_lapsing_entries(
    labels: Labels,
) -> None:
    _team(labels)
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k", "m"))

    async def value() -> str:
        plan = await _plan(default_label=["m"], dry_run=True)
        assert plan is not None
        return plan.labels_hash

    first = await value()
    labels.reach["user:cy@example.com"] = {"t", "k", "m"}  # a count moves
    labels.members["group:eng"].append("eve@example.com")
    assert await value() == first
    labels.removals.append(Removal("t", "k", 0, "default_label", est_rows=1))
    lapsing = await value()
    assert lapsing != first
    labels.grants["t"]["fay@example.com"] = "viewer"
    assert await value() != lapsing


@dataclass
class Tallies:
    """What the namespace holds for the working_for counts, and what they were asked."""

    delegators: list[str] = field(default_factory=list)
    not_by: list[tuple[str, ...]] = field(default_factory=list)
    limits: list[int] = field(default_factory=list)


@pytest.fixture
def tallies(monkeypatch: pytest.MonkeyPatch, labels: Labels) -> Tallies:
    """`t` holds 10 memory rows (4 not by the bots), 3 records and 5 current documents (2
    not by the bots); `delegators` hold a live consent for one of them."""
    from server.auth import consent
    from server.knowledge.app import document_reads
    from server.memory.app import query, records

    t = Tallies()

    async def live_row_counts_by_writer(org: str, ns: str, *, not_by: Any) -> tuple[int, int]:
        t.not_by.append(tuple(not_by))
        return 10, 4

    async def record_tally(org: str, ns: str) -> tuple[int, None]:
        return 3, None

    async def document_counts_by_writer(org: str, ns: str, *, not_by: Any) -> tuple[int, int]:
        t.not_by.append(tuple(not_by))
        return 5, 2

    async def delegators(org: str, bots: Any, limit: int) -> list[str]:
        t.limits.append(limit)
        return t.delegators[:limit]

    monkeypatch.setattr(query, "live_row_counts_by_writer", live_row_counts_by_writer)
    monkeypatch.setattr(records, "record_tally", record_tally)
    monkeypatch.setattr(document_reads, "document_counts_by_writer", document_counts_by_writer)
    monkeypatch.setattr(consent, "delegators", delegators)
    labels.stored["t"] = NamespaceLabelFacts(default_label=("k",))
    return t


async def test_a_working_for_change_counts_what_the_bots_read_before_it_is_confirmed(
    labels: Labels, tallies: Tallies
) -> None:
    tallies.delegators = ["Ada@example.com", "bo@example.com", "cy@example.com"]
    labels.grants["t"] = {"ada@example.com": "viewer"}
    labels.reach = {"user:cy@example.com": {"t"}}  # never read: no person's reach is
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None
    assert {k: v for k, v in plan.counts.items() if k.startswith("working_for")} == {
        "working_for_rows": 18,
        # Every record counts: a record keeps no writer.
        "working_for_rows_not_by_named_bots": 9,
        # bo and cy hold no grant on `t`; ada does, in any case.
        "working_for_delegators_without_grant": 2,
        "working_for_delegators_capped": False,
    }
    assert tallies.not_by == [("process:sa:x",)] * 2
    assert tallies.limits == [label_settings.DELEGATORS_READ_MAX + 1]


@pytest.mark.parametrize(
    "grants, without",
    [
        ({"group:g": "viewer"}, 1),  # bo's group holds it, cy holds nothing
        ({"everyone": "viewer"}, 0),
        ({"public": "viewer"}, 0),
    ],
    ids=["a group", "everyone", "the public principal"],
)
async def test_a_delegator_holds_a_grant_through_a_group_everyone_or_the_public(
    labels: Labels, tallies: Tallies, grants: dict[str, str], without: int
) -> None:
    tallies.delegators = ["bo@example.com", "cy@example.com"]
    labels.grants["t"] = grants
    labels.members = {"group:g": ["bo@example.com"]}
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None
    assert plan.counts["working_for_delegators_without_grant"] == without


async def test_the_delegators_counted_stop_at_the_cap_and_say_so(
    labels: Labels, tallies: Tallies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(label_settings, "DELEGATORS_READ_MAX", 3)
    tallies.delegators = [f"p{i}@example.com" for i in range(5)]
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None
    assert plan.counts["working_for_delegators_without_grant"] == 3
    assert plan.counts["working_for_delegators_capped"] is True


async def test_the_counts_take_one_round_of_reads_at_any_number_of_delegators(
    labels: Labels, tallies: Tallies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over 5,001 consents the four reads are in flight together, which a barrier only they
    reach proves, and no delegator's reach is read: one round of statements, whatever the
    number of people."""
    from server.auth import consent
    from server.knowledge.app import document_reads
    from server.memory.app import query, records

    together = asyncio.Barrier(4)
    reached: list[str] = []

    async def at_once[T](value: T) -> T:
        async with asyncio.timeout(5):
            await together.wait()
        return value

    async def counts(org: str, ns: str, *, not_by: Any) -> tuple[int, int]:
        return await at_once((1, 1))

    async def record_tally(org: str, ns: str) -> tuple[int, None]:
        return await at_once((1, None))

    async def delegators(org: str, bots: Any, limit: int) -> list[str]:
        return await at_once([f"p{i}@example.com" for i in range(limit)])

    async def audience_namespaces(org: str, audience: reach.Audience) -> frozenset[str]:
        reached.append(audience.wire())
        return frozenset()

    monkeypatch.setattr(query, "live_row_counts_by_writer", counts)
    monkeypatch.setattr(records, "record_tally", record_tally)
    monkeypatch.setattr(document_reads, "document_counts_by_writer", counts)
    monkeypatch.setattr(consent, "delegators", delegators)
    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    labels.grants["t"] = {"p0@example.com": "viewer"}
    plan = await _plan(working_for=["x"], dry_run=True)
    assert plan is not None
    assert plan.counts["working_for_delegators_without_grant"] == 4_999
    assert plan.counts["working_for_delegators_capped"] is True
    # No person's reach is read: the change adds no namespace to the label.
    assert reached == []


async def test_the_counts_share_one_label_scope_built_before_they_start(
    labels: Labels, tallies: Tallies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request keeps a label scope only once it is built, so counts started together
    would each build it; the dry run builds it first and they read it."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import document_reads
    from server.memory.app import query, records

    built: list[tuple[str, ...] | None] = []

    async def build(
        auth: Any, org: str, targets: tuple[str, ...] | None, removals: Any
    ) -> label_scope.LabelScope:
        built.append(targets)
        await asyncio.sleep(0)  # a build reads the store
        return label_scope.LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def no_shadows(org: str, scope: label_scope.LabelScope) -> label_scope.LabelScope:
        return scope

    def scoped(value: Any) -> Any:
        async def count(org: str, ns: str, **_: Any) -> Any:
            await label_scope.where({}, org=org, targets=[ns])
            return value

        return count

    monkeypatch.setattr(namespace_labels, "_scope", build)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(namespace_labels, "_with_shadows", no_shadows)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(query, "live_row_counts_by_writer", scoped((10, 4)))
    monkeypatch.setattr(records, "record_tally", scoped((3, None)))
    monkeypatch.setattr(document_reads, "document_counts_by_writer", scoped((5, 2)))
    admin = AuthInfo(
        subject=ADMIN, org=ORG, namespaces=("t",), roles=(Role.ADMIN,), is_service_account=False
    )
    set_current_auth(admin)
    try:
        plan = await _plan(working_for=["x"], dry_run=True)
    finally:
        set_current_auth(None)
    assert plan is not None and plan.counts["working_for_rows"] == 18
    assert built == [("t",)]


async def test_a_failed_read_cancels_the_counts_still_running(
    labels: Labels, tallies: Tallies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The consent read fails while a count runs: the count is cancelled before the dry run
    answers, so no statement outlives it."""
    from server.auth import consent
    from server.memory.app import query

    started, cancelled = asyncio.Event(), []

    async def running(org: str, ns: str, *, not_by: Any) -> tuple[int, int]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(ns)
            raise
        return 0, 0

    async def unread(org: str, bots: Any, limit: int) -> list[str]:
        await started.wait()
        raise consent.ConsentUnavailable("Loom could not read the consent now; retry")

    monkeypatch.setattr(query, "live_row_counts_by_writer", running)
    monkeypatch.setattr(consent, "delegators", unread)
    with pytest.raises(consent.ConsentUnavailable):
        await _plan(working_for=["x"], dry_run=True)
    assert cancelled == ["t"]


async def test_the_hash_ignores_what_the_bots_read(labels: Labels, tallies: Tallies) -> None:
    async def value() -> str:
        plan = await _plan(working_for=["x"], dry_run=True)
        assert plan is not None
        return plan.labels_hash

    first = await value()
    tallies.delegators.append("eve@example.com")  # a new consent moves a count
    assert await value() == first


@pytest.mark.parametrize(
    "stored, fields",
    [
        # Only the default label changes.
        (NamespaceLabelFacts(default_label=("k",)), {"default_label": ["m"]}),
        # The bots are the stored ones.
        (NamespaceLabelFacts(default_label=("k",), working_for=("x",)), {"default_label": ["m"]}),
        # The bots are removed.
        (NamespaceLabelFacts(default_label=("k",), working_for=("x",)), {"working_for": []}),
    ],
)
async def test_no_count_of_what_bots_read_unless_working_for_changes_to_a_non_empty_list(
    labels: Labels, tallies: Tallies, stored: NamespaceLabelFacts, fields: dict[str, Any]
) -> None:
    labels.stored["t"] = stored
    plan = await _plan(**fields, dry_run=True)
    assert plan is not None and "working_for_rows" not in plan.counts
    assert not tallies.not_by and not tallies.limits


# -- the handlers ------------------------------------------------------------------------


class _CH:
    """A namespace's registry row under ClickHouse alone; `stored` None before it exists."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, dict[str, Any]]] = []
        self.stored: dict[str, Any] | None = {
            "owner_email": OWNER,
            "tags": ["auto-registered"],
            "description": "plans",
            "visibility": "private",
            "active": True,
            "conversation_logging_enabled": False,
            "attribution_opt_out": "[]",
            "created_at": datetime(2026, 1, 1),
            "updated_at": datetime(2026, 1, 2),
        }

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        found = self.stored is not None and "FROM loom.namespaces" in sql
        return dict(self.stored) if found and self.stored is not None else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.extend((table, dict(r)) for r in rows)


@dataclass
class _OptOut:
    """A planned change of the attribution opt-out list whose part is `hash`."""

    hash: str

    def column(self) -> dict[str, str]:
        return {"attribution_opt_out": "[]"}

    def preview(self, preview_sha256: str) -> AttributionPreview:
        return AttributionPreview(meeting_maps=1, added=1, preview_sha256=preview_sha256)


@pytest.fixture
def attribution(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """`opt_out` is the attribution part a call sending the opt-out list plans, `after`
    each such change audited and `rewrites` each list's rewrite started, with the
    statement bound and sequential reads its task takes from where it starts."""
    state = SimpleNamespace(opt_out=_OptOut("a" * 64), after=[], rewrites=[])

    async def plan(input: Any, *_a: Any, **_k: Any) -> _OptOut | None:
        return state.opt_out if attribution_settings.changes(input) else None

    async def audit_change(org: str, ns: str, change: Any, **_: Any) -> None:
        state.after.append(change.hash)

    def start_rewrite(org: str, ns: str) -> None:
        state.rewrites.append((ns, statement_timeout_var.get(), sequential_reads_active()))

    monkeypatch.setattr(attribution_settings, "plan", plan)
    monkeypatch.setattr(attribution_settings, "audit_change", audit_change)
    monkeypatch.setattr(attribution_settings, "start_rewrite", start_rewrite)
    return state


@pytest.fixture
def registry(
    monkeypatch: pytest.MonkeyPatch, labels: Labels, attribution: SimpleNamespace
) -> Iterator[SimpleNamespace]:
    """`t` registered by `OWNER`, who administers it and makes the call, and the
    `attribution` stubs."""
    ch = _CH()
    state = attribution
    state.ch, state.admin = ch, True

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return bool(state.admin)

    async def fleet_at(_ch: Any, migration: int) -> bool:
        if migration == label_scope.LABEL_READER_MIGRATION:
            return labels.fleet
        return migration == namespace_lifecycle.LIFECYCLE_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(register, "get_client", lambda: ch)
    monkeypatch.setattr(register, "_is_admin", is_admin)
    with acting_as(principal(subject=OWNER, service_account=False)):
        yield state


def _register(**fields: Any) -> NamespaceRegisterInput:
    return NamespaceRegisterInput(
        org=ORG, namespace="t", owner_email=OWNER, tags=["auto-registered"], **fields
    )


def _rows(ch: _CH) -> list[dict[str, Any]]:
    return [r for table, r in ch.inserts if table == "loom.namespaces"]


async def test_a_dry_run_answers_the_counts_and_writes_nothing(
    labels: Labels, registry: SimpleNamespace
) -> None:
    _team(labels)
    out = await register.handle_namespace_register(_register(default_label=["k"], dry_run=True))

    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None and out.label_preview is not None and not out.registered
    assert out.label_preview.preview_sha256 == settings_preview.sha256(labels=plan.labels_hash)
    assert out.label_preview.persons_losing == 2 and out.label_settings is None
    assert registry.ch.inserts == [] and labels.puts == [] and labels.events == []


async def test_a_change_sent_without_the_value_answers_its_dry_run(
    labels: Labels, registry: SimpleNamespace
) -> None:
    out = await register.handle_namespace_register(_register(default_label=["k"]))
    assert out.label_preview is not None and out.label_preview.preview_sha256
    assert not out.registered and labels.puts == [] and registry.ch.inserts == []


async def test_the_dry_runs_value_confirms_the_change_once(
    labels: Labels, registry: SimpleNamespace
) -> None:
    dry = await register.handle_namespace_register(_register(default_label=["k"], dry_run=True))
    assert dry.label_preview is not None
    value = dry.label_preview.preview_sha256

    done = await register.handle_namespace_register(
        _register(default_label=["k"], preview_sha256=value)
    )

    assert done.registered and done.label_preview is not None
    assert done.label_preview.preview_sha256 == ""
    assert done.label_settings is not None and done.label_settings.default_label == ["k"]
    [(ns, set_by, written)] = labels.puts
    assert (ns, written.default_label, written.declassify_role) == ("t", ("k",), "admin")
    assert set_by.endswith(OWNER)
    [(event, subject)] = labels.events
    assert event == label_settings.CHANGED_EVENT
    assert subject["from"] == {"default_label": []} and subject["to"] == {"default_label": ["k"]}
    assert subject["preview_sha256"] == value and subject["counts"]["caller_keeps"] is True


async def test_a_bare_decision_hash_is_no_preview_value(
    labels: Labels, registry: SimpleNamespace
) -> None:
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    with pytest.raises(PreconditionFailedError) as refused:
        await register.handle_namespace_register(
            _register(default_label=["k"], preview_sha256=plan.labels_hash)
        )
    assert refused.value.extra["reason"] == "preview_changed"
    assert labels.puts == [] and registry.ch.inserts == []


async def test_a_grant_added_since_the_dry_run_refuses_the_confirm(
    labels: Labels, registry: SimpleNamespace
) -> None:
    dry = await register.handle_namespace_register(_register(default_label=["k"], dry_run=True))
    assert dry.label_preview is not None
    labels.grants["t"] = {"fay@example.com": "viewer"}

    with pytest.raises(PreconditionFailedError) as refused:
        await register.handle_namespace_register(
            _register(default_label=["k"], preview_sha256=dry.label_preview.preview_sha256)
        )
    assert refused.value.extra["reason"] == "preview_changed"
    assert labels.puts == [] and labels.events == [] and registry.ch.inserts == []


async def test_a_consent_read_that_fails_answers_503_and_stores_nothing(
    labels: Labels, registry: SimpleNamespace, tallies: Tallies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run and its confirm both count the bots' delegators, so neither answers
    without them."""
    from server.auth import consent

    dry = await register.handle_namespace_register(_register(working_for=["x"], dry_run=True))
    assert dry.label_preview is not None

    async def unread(org: str, bots: Any, limit: int) -> list[str]:
        raise consent.ConsentUnavailable("Loom could not read the consent now; retry")

    monkeypatch.setattr(consent, "delegators", unread)
    for fields in ({"dry_run": True}, {"preview_sha256": dry.label_preview.preview_sha256}):
        with pytest.raises(consent.ConsentUnavailable) as failed:
            await register.handle_namespace_register(_register(working_for=["x"], **fields))
        assert failed.value.status_code == 503
    assert labels.puts == [] and labels.events == [] and registry.ch.inserts == []


async def test_one_value_confirms_the_opt_out_list_and_the_label_together(
    labels: Labels, registry: SimpleNamespace
) -> None:
    both = {"default_label": ["k"], "attribution_opt_out_add": ["Ana <ana@example.com>"]}
    dry = await register.handle_namespace_register(_register(**both, dry_run=True))
    assert dry.label_preview is not None and dry.attribution_preview is not None
    value = dry.label_preview.preview_sha256
    assert dry.attribution_preview.preview_sha256 == value

    registry.opt_out = _OptOut("b" * 64)  # the opt-out part changed since
    with pytest.raises(PreconditionFailedError):
        await register.handle_namespace_register(_register(**both, preview_sha256=value))
    assert labels.puts == [] and registry.ch.inserts == [] and registry.after == []

    registry.opt_out = _OptOut("a" * 64)
    labels.grants["t"] = {"fay@example.com": "viewer"}  # the label part changed since
    with pytest.raises(PreconditionFailedError):
        await register.handle_namespace_register(_register(**both, preview_sha256=value))
    assert labels.puts == [] and registry.ch.inserts == [] and registry.after == []

    labels.grants.clear()
    done = await register.handle_namespace_register(_register(**both, preview_sha256=value))
    assert done.registered and len(_rows(registry.ch)) == 1 and len(labels.puts) == 1
    # the rewrite starts once the account lock is released, free of its bounds
    assert registry.after == ["a" * 64] and registry.rewrites == [("t", 0.0, False)]


async def test_label_person_writes_is_stored_with_no_value_and_echoed(
    labels: Labels, registry: SimpleNamespace
) -> None:
    dry = await register.handle_namespace_register(
        _register(label_person_writes=True, dry_run=True)
    )
    assert dry.label_person_writes is True and not dry.registered
    assert labels.puts == [] and registry.ch.inserts == []

    out = await register.handle_namespace_register(_register(label_person_writes=True))
    assert out.registered and out.label_person_writes is True and out.label_preview is None
    assert out.label_settings is not None and out.label_settings.label_person_writes is True
    [(_, _, written)] = labels.puts
    assert written.label_person_writes is True
    [(_, subject)] = labels.events
    assert subject["preview_sha256"] == ""

    assert (await register.handle_namespace_register(_register(description="x"))).registered
    assert await register.handle_namespace_register(_register(label_person_writes=True))
    assert len(labels.puts) == 1  # a call that omits it, or sends it unchanged, stores none


async def test_the_owner_completing_the_registration_may_not_change_one(
    labels: Labels, registry: SimpleNamespace
) -> None:
    registry.admin = False
    with pytest.raises(AuthInsufficientError):
        await register.handle_namespace_register(_register(declassify_review=True))
    assert labels.puts == [] and registry.ch.inserts == []
    assert (await register.handle_namespace_register(_register(description="x"))).registered


@pytest.fixture
def retention_refused(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Retention admission on a ClickHouse-only deployment refuses every namespace's own
    value, as when the TTL would pass `max_query_size`; the names it refused."""
    from server.storage import retention_admission

    refused: list[str] = []

    @asynccontextmanager
    async def claim() -> Any:
        yield

    async def admit_named(ch: Any, org: str, namespace: str, days: int, warm: int) -> None:
        refused.append(namespace)
        raise PreconditionFailedError("the TTL would pass max_query_size")

    monkeypatch.setattr(register, "retention_clauses_change", claim)
    monkeypatch.setattr(retention_admission, "admit_named", admit_named)
    return refused


async def test_a_registration_retention_admission_refuses_stores_no_label_setting(
    labels: Labels, registry: SimpleNamespace, retention_refused: list[str]
) -> None:
    """Fails when the label settings change before retention admission refuses the call:
    the caller is told nothing was stored, and labelling stays on."""
    with pytest.raises(PreconditionFailedError):
        await register.handle_namespace_register(
            _register(retention_days=400, label_person_writes=True)
        )
    assert retention_refused == ["t"]
    assert labels.puts == [] and registry.ch.inserts == []


async def test_a_refused_first_registration_stores_no_label_setting_for_the_name(
    labels: Labels, registry: SimpleNamespace, retention_refused: list[str]
) -> None:
    """Fails when a name nobody registered keeps the label settings of a refused first
    registration, which whoever registers it next would inherit."""
    registry.ch.stored = None
    with pytest.raises(PreconditionFailedError):
        await register.handle_namespace_register(
            _register(retention_days=400, label_person_writes=True)
        )
    assert retention_refused == ["t"]
    assert labels.puts == [] and registry.ch.inserts == []


async def test_a_label_write_that_fails_leaves_a_new_namespace_whole(
    monkeypatch: pytest.MonkeyPatch, labels: Labels, registry: SimpleNamespace
) -> None:
    """The label write is the account lock's last: one that fails leaves the namespace the
    call registered with its creator's admin grant and its opt-out list audited, the list's
    rewrite started once the lock is released. The new namespace's dry run hashed the grant
    the retry reads back, so the label part of its value still holds."""
    registry.ch.stored = None
    body = {"default_label": ["k"], "attribution_opt_out_add": ["Ana <ana@example.com>"]}
    dry = await register.handle_namespace_register(_register(**body, dry_run=True))
    first = await label_settings.plan(
        _register(**body, dry_run=True), registry.ch, collection=False, caller=OWNER, fresh=True
    )
    assert dry.label_preview is not None and first is not None
    value = dry.label_preview.preview_sha256
    assert value == settings_preview.sha256(attribution="a" * 64, labels=first.labels_hash)
    put_settings = namespace_labels.put_settings

    async def refused(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the label store is down")

    monkeypatch.setattr(namespace_labels, "put_settings", refused)
    with pytest.raises(RuntimeError):
        await register.handle_namespace_register(_register(**body, preview_sha256=value))

    [grant] = [r for table, r in registry.ch.inserts if table == "loom.namespace_grants"]
    assert (grant["subject"], grant["role"]) == (OWNER, "admin")
    assert registry.after == ["a" * 64] and registry.rewrites == [("t", 0.0, False)]
    assert labels.puts == [] and labels.events == []
    registry.ch.stored, labels.grants["t"] = _rows(registry.ch)[-1], {OWNER: "admin"}
    monkeypatch.setattr(namespace_labels, "put_settings", put_settings)
    # the opt-out list is stored by now: the retry sends the label alone
    again = await register.handle_namespace_register(_register(default_label=["k"], dry_run=True))
    assert again.label_preview is not None
    assert again.label_preview.preview_sha256 == settings_preview.sha256(labels=first.labels_hash)
    done = await register.handle_namespace_register(
        _register(default_label=["k"], preview_sha256=again.label_preview.preview_sha256)
    )
    assert done.registered and [w.default_label for _, _, w in labels.puts] == [("k",)]
    assert registry.after == ["a" * 64] and len(registry.rewrites) == 1


@pytest.fixture
def collection(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`col-p`, an active collection, and its settings handler."""
    from contextlib import asynccontextmanager

    from server.identity.app import collection_settings as h

    @asynccontextmanager
    async def held(org: str, ns: str) -> Any:
        with own_write_reads(), statement_timeout(10):  # the account lock's bounds
            yield

    async def fetch(org: str, ns: str, **_: Any) -> dict[str, Any]:
        return {
            "namespace": ns,
            "kind": "collection",
            "active": True,
            "archived_on": None,
            "preferred_namespaces": [],
            "archived_down_rank_factor": None,
            "updated_at": datetime(2026, 1, 2),
        }

    monkeypatch.setattr(h, "account_change", held)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", fetch)
    monkeypatch.setattr(h.collections_repo, "fetch", fetch)
    monkeypatch.setattr(h, "get_client", lambda: None)
    monkeypatch.setattr(h, "writer_actor", lambda fallback="": f"human:{ADMIN}")
    return h


async def test_a_collection_sets_its_label_settings_alone(
    labels: Labels, collection: ModuleType
) -> None:
    labels.group_roles[("group:eng", "col-p")] = Role.VIEWER

    out = await collection.handle_collection_settings_set(
        CollectionSettingsSetInput(
            org=ORG, namespace="col-p", declassify_role="group:eng", declassify_review=True
        )
    )

    assert out.changed and out.label_preview is None
    assert out.label_settings is not None
    assert out.label_settings.declassify_role == "group:eng"
    [(ns, set_by, _)] = labels.puts
    assert (ns, set_by) == ("col-p", f"human:{ADMIN}")


async def test_a_label_write_that_fails_leaves_a_collections_opt_out_list_audited(
    monkeypatch: pytest.MonkeyPatch,
    labels: Labels,
    attribution: SimpleNamespace,
    collection: ModuleType,
) -> None:
    async def refused(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the label store is down")

    async def written(org: str, rows: list[dict[str, Any]], **_: Any) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(namespace_labels, "put_settings", refused)
    monkeypatch.setattr(collection.namespace_rows, "write", written)
    sent = CollectionSettingsSetInput(
        org=ORG,
        namespace="col-p",
        declassify_review=True,
        attribution_opt_out_add=["Ana <ana@example.com>"],
        preview_sha256=settings_preview.sha256(attribution="a" * 64),
    )
    with pytest.raises(RuntimeError):
        await collection.handle_collection_settings_set(sent)
    assert attribution.after == ["a" * 64] and labels.events == []
    assert attribution.rewrites == [("col-p", 0.0, False)]


# -- read-back, journal and MCP ----------------------------------------------------------


async def test_the_settings_read_back_name_only_namespaces_the_caller_reads(
    labels: Labels,
) -> None:
    assert await label_settings.settings_out(ORG, "t") is None
    labels.stored["t"] = NamespaceLabelFacts(default_label=("hr", "k"), working_for=("x",))
    out = await label_settings.settings_out(ORG, "t")
    assert out is not None and out.default_label == ["k"] and out.default_label_hidden == 1
    assert out.working_for == ["x"]


async def test_namespace_get_answers_without_label_settings_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, labels: Labels
) -> None:
    """With auth off the gate reads no label state, so a label state that cannot be read
    leaves `namespace.get` without `label_settings`, noted as `collection.list` notes it,
    rather than failing the settings read."""
    labels.stored["t"] = NamespaceLabelFacts(declassify_review=True)
    assert await register._label_settings_read(ORG, "t") is not None

    async def unread(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        raise namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "settings_of", unread)
    with degradations.scoped() as notes:
        assert await register._label_settings_read(ORG, "t") is None
    assert [n for n in notes if str(n).startswith("namespace.get: label_settings_unread")]


async def test_a_page_of_settings_checks_each_label_namespace_once(
    monkeypatch: pytest.MonkeyPatch, labels: Labels
) -> None:
    """A `collection.list` page reads back many collections' settings: a label namespace
    several of them name is checked once, and one with no setting is left out."""
    asked: list[str] = []

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        asked.append(ns)
        return ns in labels.readable

    monkeypatch.setattr(authz, "row_reach", row_reach)
    page = {
        "col-a": NamespaceLabelFacts(default_label=("hr", "k")),
        "col-b": NamespaceLabelFacts(default_label=("k",), declassify_review=True),
        "col-c": NamespaceLabelFacts(),
    }
    out = await label_settings.settings_out_of(ORG, page)
    assert sorted(out) == ["col-a", "col-b"] and sorted(asked) == ["hr", "k"]
    assert (out["col-a"].default_label, out["col-a"].default_label_hidden) == (["k"], 1)
    assert (out["col-b"].default_label, out["col-b"].default_label_hidden) == (["k"], 0)


@pytest.mark.parametrize(
    ("old", "new", "restrictive", "widening"),
    [
        ({}, {"default_label": ["k"]}, {"default_label"}, set()),
        ({"default_label": ["k"]}, {}, set(), {"default_label"}),
        ({}, {"working_for": ["x"]}, set(), {"working_for"}),
        ({}, {"declassify_role": "group:eng"}, set(), {"declassify_role"}),
        ({"declassify_role": "group:eng"}, {}, {"declassify_role"}, set()),
        ({}, {"declassify_review": True}, {"declassify_review"}, set()),
        ({}, {"label_person_writes": True}, {"label_person_writes"}, set()),
    ],
)
def test_a_change_is_journalled_by_its_effect(
    old: dict[str, Any], new: dict[str, Any], restrictive: set[str], widening: set[str]
) -> None:
    def row(settings: dict[str, Any]) -> dict[str, Any]:
        facts = namespace_labels.with_settings(NamespaceLabelFacts(), **settings)
        return label_settings._journalled(ORG, "t", facts)

    found = governance_fields.classify(label_settings.TABLE, row(old), row(new))
    assert set(found.restrictive) == restrictive and set(found.widening) == widening
    assert not found.unlisted


@pytest.mark.parametrize("name", LABEL_FIELDS)
def test_mcp_refuses_every_label_field_and_its_dry_run(name: str) -> None:
    value: Any = {
        "default_label": ["k"],
        "working_for": [],
        "declassify_role": "admin",
        "label_person_writes": False,
        "declassify_review": False,
    }[name]
    # Each op's hook is called with its own input model, as the transport calls it.
    for op, model, empty in (
        ("namespace.register", _register(**{name: value}, dry_run=True), _register()),
        ("collection.settings_set", _change(**{name: value}, dry_run=True), _change()),
    ):
        person_fields = OPERATIONS_BY_NAME[op].person_fields
        assert person_fields is not None and person_fields(model) == (name,)
        assert person_fields(empty) == ()
