"""A namespace's label settings on `namespace.register` and `collection.settings_set`: a
change of the default label or of the bots it works for is an org admin's, answers a dry
run with its counts and one `preview_sha256` first, and is stored only when the value sent
back still holds; the other three settings are the namespace admin's and need no value.
Every refused value writes nothing, and MCP refuses every label field."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines, namespace_labels, reach, sharing
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import governance_fields, label_scope
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import Removal
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_attribution import AttributionPreview
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.api.models_labels import LABEL_FIELDS
from server.identity.app import attribution_settings, label_settings, namespace_lifecycle
from server.identity.app import namespace as register
from server.identity.domain import settings_preview, widening
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME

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


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Labels:
    w = Labels()

    async def stored_settings(org: str, ns: str) -> NamespaceLabelFacts:
        return w.stored.get(ns, NamespaceLabelFacts())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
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

    async def active_on(org: str, ns: str, **_: Any) -> list[dict[str, str]]:
        return [{"subject": s, "role": r} for s, r in w.grants.get(ns, {}).items()]

    async def audience_namespaces(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset(w.reach.get(audience.wire(), set()))

    async def emit(event: str, **kw: Any) -> str:
        w.events.append((event, kw["subject"]))
        return ""

    monkeypatch.setattr(namespace_labels, "stored_settings", stored_settings)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "put_settings", put_settings)
    monkeypatch.setattr(namespace_labels, "entries_of", entries_of)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(machines, "get", get_bot)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.org_admin)
    monkeypatch.setattr(sharing, "granted_role", granted_role)
    monkeypatch.setattr(sharing, "members_by_group", members_by_group)
    monkeypatch.setattr(label_settings.grants_repo, "active_on", active_on)
    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    monkeypatch.setattr(label_settings.audit, "emit", emit)
    monkeypatch.setattr(label_settings, "current_auth", lambda: SimpleNamespace(subject=ADMIN))
    return w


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


async def test_the_namespace_itself_is_refused(labels: Labels) -> None:
    with pytest.raises(ValidationError) as refused:
        await _plan(default_label=["t"], dry_run=True)
    assert refused.value.extra["reason"] == "label_namespace_unreadable"


async def test_a_reach_that_could_not_be_checked_refuses_with_a_retry(labels: Labels) -> None:
    labels.unverified = {"k"}
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await _plan(default_label=["k"], dry_run=True)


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
        "persons_losing": 2,
        "groups_losing": 1,
        "rows_withheld": 0,
        "admins_losing": ["bo@example.com"],
        "admins_losing_total": 1,
        "caller_keeps": True,
        "preview_sha256": "v",
    }


async def test_the_named_admins_stop_at_twenty_with_the_total(labels: Labels) -> None:
    labels.grants["t"] = {f"a{i:02}@example.com": "admin" for i in range(25)}
    plan = await _plan(default_label=["k"], dry_run=True)
    assert plan is not None
    preview = plan.preview("")
    assert preview is not None and preview.admins_losing_total == 25
    assert preview.admins_losing == [f"a{i:02}@example.com" for i in range(20)]


async def test_a_caller_who_lacks_a_kept_namespace_does_not_keep_reach(labels: Labels) -> None:
    labels.stored["t"] = NamespaceLabelFacts(default_label=("m",))
    labels.readable = {"k"}
    labels.grants["t"] = {ADMIN: "admin"}
    plan = await _plan(default_label=["k", "m"], dry_run=True)
    assert plan is not None and plan.counts["caller_keeps"] is False
    assert plan.counts["admins_losing"] == [ADMIN]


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
    labels: Labels,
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


# -- the handlers ------------------------------------------------------------------------


class _CH:
    """A namespace's registry row under ClickHouse alone."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, dict[str, Any]]] = []
        self.stored = {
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
        return dict(self.stored) if "FROM loom.namespaces" in sql else None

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
def registry(monkeypatch: pytest.MonkeyPatch, labels: Labels) -> SimpleNamespace:
    """`t` registered, administered by the caller; `opt_out` is the attribution part a call
    sending the opt-out list plans, `after` each such change confirmed."""
    ch = _CH()
    state = SimpleNamespace(ch=ch, admin=True, opt_out=_OptOut("a" * 64), after=[])

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return bool(state.admin)

    async def plan(input: Any, *_a: Any, **_k: Any) -> _OptOut | None:
        return state.opt_out if attribution_settings.changes(input) else None

    async def after_write(org: str, ns: str, change: Any, **_: Any) -> None:
        state.after.append(change.hash)

    async def fleet_at(_ch: Any, migration: int) -> bool:
        if migration == label_scope.LABEL_READER_MIGRATION:
            return labels.fleet
        return migration == namespace_lifecycle.LIFECYCLE_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(register, "get_client", lambda: ch)
    monkeypatch.setattr(register, "resolve_subject", lambda *_a, **_k: OWNER)
    monkeypatch.setattr(register, "_is_admin", is_admin)
    monkeypatch.setattr(attribution_settings, "plan", plan)
    monkeypatch.setattr(attribution_settings, "after_write", after_write)
    return state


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
    assert registry.after == ["a" * 64]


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


async def test_a_collection_sets_its_label_settings_alone(
    monkeypatch: pytest.MonkeyPatch, labels: Labels
) -> None:
    from contextlib import asynccontextmanager

    from server.identity.app import collection_settings as h

    @asynccontextmanager
    async def held(org: str, ns: str) -> Any:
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
    labels.group_roles[("group:eng", "col-p")] = Role.VIEWER

    out = await h.handle_collection_settings_set(
        CollectionSettingsSetInput(
            org=ORG, namespace="col-p", declassify_role="group:eng", declassify_review=True
        )
    )

    assert out.changed and out.label_preview is None
    assert out.label_settings is not None
    assert out.label_settings.declassify_role == "group:eng"
    [(ns, set_by, _)] = labels.puts
    assert (ns, set_by) == ("col-p", f"human:{ADMIN}")


# -- read-back, journal and MCP ----------------------------------------------------------


async def test_the_settings_read_back_name_only_namespaces_the_caller_reads(
    labels: Labels,
) -> None:
    assert await label_settings.settings_out(ORG, "t") is None
    labels.stored["t"] = NamespaceLabelFacts(default_label=("hr", "k"), working_for=("x",))
    out = await label_settings.settings_out(ORG, "t")
    assert out is not None and out.default_label == ["k"] and out.default_label_hidden == 1
    assert out.working_for == ["x"]


async def test_a_collection_whose_label_the_request_does_not_hold_is_not_listed(
    monkeypatch: pytest.MonkeyPatch, labels: Labels
) -> None:
    """`collection.list` reads a labelled collection the request does not hold as the gate
    does, missing: neither its name nor its count is listed."""
    from server.identity.api.models_collections import CollectionListInput
    from server.identity.app import collections, namespace_membership

    async def tree(org: str) -> Any:
        return SimpleNamespace(parent={"col-a": "", "col-p": ""})

    async def readable(*_a: Any) -> list[str]:
        return ["col-a", "col-p"]

    async def roles(_auth: Any, _org: str, names: list[str]) -> dict[str, Role | None]:
        return dict.fromkeys(names, Role.VIEWER)

    async def hidden_names(org: str) -> list[str]:
        return ["col-p"]

    async def no_titles(*_a: Any) -> dict[str, Any]:
        return {}

    async def none_taken(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(collections, "current_auth", lambda: object())
    monkeypatch.setattr(collections.sharing, "tree", tree)
    monkeypatch.setattr(collections.sharing, "readable", readable)
    monkeypatch.setattr(collections.sharing, "roles", roles)
    monkeypatch.setattr(namespace_labels, "hidden_names", hidden_names)
    monkeypatch.setattr(collections.namespaces_repo, "labels", no_titles)
    monkeypatch.setattr(namespace_membership, "taken_up", none_taken)
    out = await collections.handle_collection_list(CollectionListInput(org=ORG))
    assert [c.namespace for c in out.collections] == ["col-a"] and out.next_cursor is None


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
    for op, model in (
        ("namespace.register", _register(**{name: value}, dry_run=True)),
        ("collection.settings_set", _change(**{name: value}, dry_run=True)),
    ):
        person_fields = OPERATIONS_BY_NAME[op].person_fields
        assert person_fields is not None and person_fields(model) == (name,)
        assert person_fields(_register()) == ()
