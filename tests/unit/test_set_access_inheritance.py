"""`code.repo.set_access` and branch inheritance: a call on a trunk gives every branch that
takes its readers the same access and leaves the others alone, in an order that leaves a
branch narrower than its trunk when it stops part-way; a branch change that sets it apart
stops it taking them; and turning them on again is refused where the gate would not read
the branch through its trunk, and confirmed through a preview on a restricted repository."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import authz, grant_claims
from server.code.api.models_repos import CodeRepoSetAccessInput
from server.code.app import repo_admin as h
from server.code.app import repos as repos_app
from server.code.app.audit_names import listed_namespaces
from server.code.app.index import maintainers, registry
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.inheritance import BranchAccess
from server.core import request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GrantBusyError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.leases import LeaseUnavailable
from server.core.listed_names import quoted_name
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app import direct_roles
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc
from server.observability.event_args import bounded_error

ORG = "acme"
TRUNK, B1, B3 = "code-app", "code-app-1-0", "code-app-1-3"
# A branch registered while a call runs (`World.register`).
B2 = "code-app-2-0"
# The snapshot's own readers, which the world stands in for.
BRANCH_ACCESS, RESET = nc.branch_access, nc.reset


def _cfg(
    ns: str, branch: str, *, classification: str, inherits: bool | None, source: str = "registry"
) -> Any:
    return repos.RepoConfig(
        org=ORG,
        namespace=ns,
        repo="acme/app",
        git_dir="var/app.git",
        git_remote="https://example.com/acme/app.git",
        git_branch=branch,
        path_prefixes=(),
        github_token="",
        classification=classification,
        source=source,
        inherits_trunk_access=inherits,
    )


@dataclass
class World:
    """A repository whose trunk and two branches start with one classification: B3 takes
    the trunk's readers and B1 is set not to. `classes` and `policies` are each namespace's
    access, as its registry row and its directory row both store it; `rowless` the
    namespaces that have no directory row, whose first one a write records in
    `first_rows`; `configured` the operator's entries, the others being added from the
    page; `grants` its live grants; `events` the registry writes, reads and maintainer
    syncs in order; `hidden` the branches `code.repos` hides from the caller; `on_read`
    what another call changes once a namespace's directory row has been read; `branches`
    the trunk's branches as the registry lists them; `registry_unread` whether the
    registry read a trunk's write makes under its claims fails; `unread` the namespaces
    whose join rule the classification snapshot does not hold; `stale` the classification
    and join rule the snapshot still holds for a namespace whose rows another process has
    changed since; `entries` the classification of a namespace's entry, as this process
    holds it, where it differs from its rows; `claimed` the namespaces whose account claim a write
    asked for, in order; `refusing` what asking for a namespace's account claim raises;
    `removed` the branches whose registry row is gone."""

    classes: dict[str, str] = field(
        default_factory=lambda: dict.fromkeys((TRUNK, B1, B3), "standard")
    )
    policies: dict[str, str] = field(
        default_factory=lambda: {TRUNK: "approval", B1: "approval", B3: "approval"}
    )
    fields: dict[str, int] = field(default_factory=lambda: {TRUNK: 2, B1: 0, B3: 1})
    grants: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    writes: list[tuple[str, str, str, int | None]] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    hidden: set[str] = field(default_factory=set)
    on_read: dict[str, Callable[[], object]] = field(default_factory=dict)
    branches: list[str] = field(default_factory=lambda: [B1, B3])
    registry_unread: bool = False
    unread: set[str] = field(default_factory=set)
    stale: dict[str, tuple[str, str]] = field(default_factory=dict)
    entries: dict[str, str] = field(default_factory=dict)
    claimed: list[str] = field(default_factory=list)
    refusing: dict[str, Callable[[str, str], Awaitable[None]]] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    rowless: set[str] = field(default_factory=set)
    first_rows: list[tuple[str, bool, str]] = field(default_factory=list)
    configured: set[str] = field(default_factory=set)
    fail_on: str = ""
    org_admin: bool = True
    own_admin: bool = True

    def classify(self, classification: str) -> None:
        self.classes = dict.fromkeys(self.classes, classification)

    def register(self, ns: str) -> None:
        """Another call registers the branch `ns` from the trunk as the trunk stands: with
        its access, taking its readers."""
        self.classes[ns], self.policies[ns] = self.classes[TRUNK], self.policies[TRUNK]
        self.fields[ns] = inheritance.YES
        self.branches.append(ns)

    def cfg(self, ns: str) -> Any:
        branch = {TRUNK: "main", B1: "1.0", B3: "1.3", B2: "2.0"}[ns]
        held = self.fields[ns]
        return _cfg(
            ns,
            branch,
            classification=self.entries.get(ns, self.classes[ns]),
            inherits=held == 1 if held != 2 else None,
            source="config" if ns in self.configured else "registry",
        )

    def access(self, cfg: Any) -> BranchAccess:
        """The entry's access as the classification snapshot gives it: its rows', but
        what `stale` holds for it, and no join rule for one of `unread`."""
        ns = cfg.namespace
        classification, policy = self.stale.get(ns, (self.classes[ns], self.policies[ns]))
        return BranchAccess(
            field=cfg.inherits_trunk_access,
            classification=classification,
            join_policy=None if ns in self.unread else policy,
            configured=False,
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    @asynccontextmanager
    async def claimed(*_a: Any, **_k: Any) -> Any:
        yield

    @asynccontextmanager
    async def account_claimed(org: str, ns: str, **_k: Any) -> Any:
        w.claimed.append(ns)
        if ns in w.refusing:
            await w.refusing[ns](org, ns)
        yield

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    async def live_row(cfg: Any, ch: Any = None) -> dict[str, Any]:
        if cfg.namespace in w.removed:
            raise ValidationError(f"{cfg.namespace} was removed", code="NOT_A_REPO")
        return {
            "active": True,
            "classification": w.classes[cfg.namespace],
            "join_policy": w.policies[cfg.namespace],
            "inherits_trunk_access": w.fields[cfg.namespace],
        }

    async def directory_row(_ch: Any, _org: str, ns: str) -> dict[str, Any] | None:
        row = {"classification": w.classes[ns], "join_policy": w.policies[ns], "kind": "code"}
        if ns in w.on_read:
            w.on_read.pop(ns)()
        return None if ns in w.rowless else row

    async def first_row(_ch: Any, *, namespace: str, restricted: bool, join_policy: str, **_k: Any):
        w.first_rows.append((namespace, restricted, join_policy))
        w.rowless.discard(namespace)

    async def refresh(*_a: Any, **_k: Any) -> list[Any]:
        w.events.append("refresh")
        return []

    async def read_registry(*_a: Any, **_k: Any) -> bool:
        w.events.append("read")
        return not w.registry_unread

    async def sync(_org: str, ns: str, **_k: Any) -> None:
        w.events.append(("sync", ns))

    async def upsert(cfg: Any, *, classification: str, join_policy: str, **k: Any) -> None:
        if w.fail_on == cfg.namespace:
            raise BackendUnavailableError("the registry write failed")
        value = k.get("inherits_trunk_access")
        w.writes.append((cfg.namespace, classification, join_policy, value))
        w.events.append(("write", cfg.namespace))
        w.classes[cfg.namespace], w.policies[cfg.namespace] = classification, join_policy
        if value is not None:
            w.fields[cfg.namespace] = value

    async def trunk_branches(_org: str, trunk: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        given = w.access(w.cfg(trunk))
        found = tuple(w.branches)
        taking = tuple(ns for ns in found if inheritance.inherits(w.access(w.cfg(ns)), given))
        return taking, tuple(ns for ns in found if ns not in taking)

    def branches_of(_org: str, trunk: str) -> frozenset[str]:
        return frozenset(w.branches) if trunk == TRUNK else frozenset()

    async def namespace_grants(_org: str, ns: str, *, limit: int | None = None) -> Any:
        return list(w.grants.get(ns, []))

    async def holds_own_admin(*_a: Any) -> bool:
        return w.own_admin

    async def listing_gates(_auth: Any, _org: str, names: Any) -> dict[str, bool | None]:
        return {ns: None if ns in w.hidden else True for ns in names}

    monkeypatch.setattr(h, "account_change", account_claimed)
    monkeypatch.setattr(h, "admins_change", claimed)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(h, "current_auth", lambda: None)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(h, "_directory_row", directory_row)
    monkeypatch.setattr(h, "_write_directory_access", none)
    monkeypatch.setattr(registry, "insert_first_row", first_row)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", read_registry)
    monkeypatch.setattr(reg, "live_row", live_row)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: w.cfg(ns))
    monkeypatch.setattr(
        identity_directory, "branch_trunk", lambda org, ns: None if ns == TRUNK else w.cfg(TRUNK)
    )
    monkeypatch.setattr(identity_directory, "trunk_branches", trunk_branches)
    monkeypatch.setattr(identity_directory, "branches_of", branches_of)
    monkeypatch.setattr(nc, "restricted_set", none)
    monkeypatch.setattr(nc, "branch_access", w.access)
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: None)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(maintainers, "sync_quietly", sync)
    monkeypatch.setattr(repos_app, "listing_gates", listing_gates)
    monkeypatch.setattr(maintainers, "holds_own_admin", holds_own_admin)
    monkeypatch.setattr(direct_roles, "namespace_grants", namespace_grants)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.org_admin)
    monkeypatch.setattr(authz, "may_act_in_org", lambda auth, org: True)
    return w


def _signed_in(monkeypatch: pytest.MonkeyPatch, refused: Exception | None = None) -> None:
    async def restricted_refusal(*_a: Any, **_k: Any) -> Exception | None:
        return refused

    monkeypatch.setattr(h, "current_auth", lambda: SimpleNamespace(subject="alice", org=ORG))
    monkeypatch.setattr(authz, "restricted_refusal", restricted_refusal)


def _call(namespace: str, **fields: Any) -> Any:
    return h.handle_code_repo_set_access(
        CodeRepoSetAccessInput(org=ORG, namespace=namespace, **fields)
    )


async def _refused(namespace: str, **fields: Any) -> dict[str, Any]:
    with pytest.raises(ValidationError) as e:
        await _call(namespace, **fields)
    return e.value.to_detail()


@pytest.mark.asyncio
async def test_each_refusal_names_its_reason_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call the op cannot carry out writes a row, or is refused without the
    reason a client reads."""
    assert (await _refused(B1))["reason"] == "nothing_to_change"
    detail = await _refused(B1, inherits_trunk_access=True, classification="standard")
    assert detail["reason"] == "inherit_alone"
    detail = await _refused(B1, inherits_trunk_access=False, join_policy="open")
    assert detail["reason"] == "inherit_alone"
    assert (await _refused(B1, dry_run=True, join_policy="open"))["reason"] == "nothing_to_preview"
    detail = await _refused(B1, dry_run=True, inherits_trunk_access=False)
    assert detail["reason"] == "nothing_to_preview"
    # A standard repository's branch takes its trunk's readers without a preview.
    detail = await _refused(B1, dry_run=True, inherits_trunk_access=True)
    assert detail["reason"] == "nothing_to_preview"
    detail = await _refused(TRUNK, inherits_trunk_access=True)
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "trunk")
    world.policies[B1] = "closed"
    detail = await _refused(B1, inherits_trunk_access=True)
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "join_policy")
    world.policies[B1] = "approval"

    def apart(cfg: Any) -> BranchAccess:
        if cfg.namespace == TRUNK:
            return world.access(cfg)
        return BranchAccess(None, "restricted", "approval", False)

    monkeypatch.setattr(nc, "branch_access", apart)
    detail = await _refused(B1, inherits_trunk_access=True)
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "classification")
    assert world.writes == []


@pytest.mark.asyncio
async def test_an_unreadable_join_policy_refuses_turning_inheritance_on(world: World) -> None:
    world.policies[TRUNK] = None  # type: ignore[assignment]
    with pytest.raises(BackendUnavailableError):
        await _call(B1, inherits_trunk_access=True)
    assert world.writes == []


@pytest.mark.asyncio
async def test_a_trunk_narrowing_writes_the_inheriting_branches_first_and_no_other(
    world: World,
) -> None:
    """Fails when a narrowing writes the trunk before a branch that takes its readers
    (cut short, that branch would be read wider than its trunk), or touches B1."""
    out = await _call(TRUNK, join_policy="closed")
    assert world.writes == [(B3, "standard", "closed", None), (TRUNK, "standard", "closed", None)]
    assert (out.namespace, out.applied_to, out.left_unchanged) == (TRUNK, [B3], [B1])
    assert world.policies[B1] == "approval"


@pytest.mark.asyncio
async def test_a_trunk_widening_writes_the_trunk_first(world: World) -> None:
    out = await _call(TRUNK, join_policy="open")
    assert world.writes == [(TRUNK, "standard", "open", None), (B3, "standard", "open", None)]
    assert out.applied_to == [B3] and out.left_unchanged == [B1]


@pytest.mark.asyncio
async def test_a_narrowing_cut_short_leaves_the_branch_narrower(world: World) -> None:
    """Fails when a failed trunk write leaves a branch that takes its readers wider than
    the trunk; the same call again finishes the change."""
    world.fail_on = TRUNK
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, classification="restricted", join_policy="approval")
    assert world.writes == [(B3, "restricted", "approval", None)]
    world.fail_on = ""
    await _call(TRUNK, classification="restricted", join_policy="approval")
    assert world.writes[-1] == (TRUNK, "restricted", "approval", None)


@pytest.mark.asyncio
async def test_a_widening_cut_short_leaves_the_branches_it_did_not_reach_apart(
    world: World,
) -> None:
    """Fails when a widening sent again after a failed branch write claims to open that
    branch, or when the branch, opened by a call of its own, does not take the trunk's
    readers again."""
    world.fail_on = B3
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, join_policy="open")
    assert world.writes == [(TRUNK, "standard", "open", None)]
    world.fail_on = ""
    out = await _call(TRUNK, join_policy="open")
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])
    assert world.policies[B3] == "approval" and world.fields[B3] == inheritance.YES
    out = await _call(B3, join_policy="open")
    assert out.inherits_trunk_access is True
    assert inheritance.inherits(world.access(world.cfg(B3)), world.access(world.cfg(TRUNK)))


@pytest.mark.asyncio
async def test_a_restriction_that_loosens_the_join_policy_writes_the_branches_first(
    world: World,
) -> None:
    """Fails when the looser join policy, not the restriction, decides the order: cut
    short after the trunk, B3 would stay standard under a restricted trunk."""
    world.policies.update({TRUNK: "closed", B3: "closed"})
    world.fail_on = TRUNK
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, classification="restricted", join_policy="approval")
    assert world.writes == [(B3, "restricted", "approval", None)]


@pytest.mark.asyncio
async def test_a_trunk_whose_access_changed_after_it_was_read_refuses_the_call(
    world: World,
) -> None:
    """Fails when a trunk call writes a branch, or the trunk, with the join policy it read
    before another call closed the trunk: B3 would keep `approval` under a closed trunk,
    and the call again would no longer find it. Sent again, the call takes the new policy."""
    world.on_read = {TRUNK: lambda: world.policies.update({TRUNK: "closed"})}
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="restricted")
    assert world.writes == []
    await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "closed", None),
        (TRUNK, "restricted", "closed", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("restricted", "change"),
    [(True, {"classification": "standard", "confirm": TRUNK}), (False, {"join_policy": "closed"})],
    ids=["opening", "narrowing"],
)
async def test_a_branch_turned_off_while_the_call_ran_is_left_alone(
    world: World, restricted: bool, change: dict[str, str]
) -> None:
    """Fails when a trunk call writes B3 after its admin turned its trunk readers off since
    the call read the branches: the trunk's confirm would open a branch that keeps its own
    readers. The answer names B3 as left as it is."""
    if restricted:
        world.classify("restricted")
    world.on_read = {TRUNK: lambda: world.fields.update({B3: inheritance.NO})}
    out = await _call(TRUNK, **change)
    assert [ns for ns, *_ in world.writes] == [TRUNK]
    assert world.classes[B3] == ("restricted" if restricted else "standard")
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])


@pytest.mark.asyncio
async def test_a_trunk_changed_after_its_own_write_stops_the_branches(world: World) -> None:
    """Fails when an opening writes B3 after another call restricted the trunk again: B3
    would stand open under a restricted trunk."""
    world.classify("restricted")
    world.on_read = {B3: lambda: world.classes.update({TRUNK: "restricted"})}
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="standard", confirm=TRUNK)
    assert world.writes == [(TRUNK, "standard", "approval", None)]
    assert world.classes[B3] == "restricted"


@pytest.mark.asyncio
async def test_a_trunk_call_reads_the_registry_once_after_every_write(world: World) -> None:
    """Fails when a branch's write reads the whole registry, when the trunk's write does
    not read it before it writes, or when a sync runs before the snapshot holds every
    write."""
    await _call(TRUNK, join_policy="closed")
    assert world.events == [
        "refresh",
        ("write", B3),
        "read",
        ("write", TRUNK),
        "refresh",
        ("sync", B3),
        ("sync", TRUNK),
    ]


@pytest.mark.asyncio
async def test_a_branch_registered_since_the_call_found_the_branches_refuses_the_trunk_s_write(
    world: World,
) -> None:
    """Fails when a trunk call restricts the trunk although a branch was registered from
    it since the call found its branches: the branch, which no write of the call reached,
    would stay standard under a restricted trunk. Sent again, the call restricts that
    branch before the trunk."""
    world.on_read = {TRUNK: lambda: world.register(B2)}
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="restricted")
    assert world.writes == [(B3, "restricted", "approval", None)]
    assert (world.classes[TRUNK], world.classes[B2]) == ("standard", "standard")
    out = await _call(TRUNK, classification="restricted")
    assert world.writes[1:] == [
        (B2, "restricted", "approval", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B2], [B1, B3])


@pytest.mark.asyncio
async def test_a_widening_refuses_before_its_first_write_where_a_branch_was_registered_since(
    world: World,
) -> None:
    """Fails when an opening writes the trunk although a branch was registered from it
    since the call found its branches: the answer would name neither that branch nor that
    it stays restricted."""
    world.classify("restricted")
    world.on_read = {TRUNK: lambda: world.register(B2)}
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="standard", confirm=TRUNK)
    assert world.writes == []
    out = await _call(TRUNK, classification="standard", confirm=TRUNK)
    assert [ns for ns, *_ in world.writes] == [TRUNK, B3, B2]
    assert (out.applied_to, out.left_unchanged) == ([B3, B2], [B1])


@pytest.mark.asyncio
async def test_a_narrowing_decides_by_its_rows_a_branch_the_snapshot_holds_no_join_rule_for(
    world: World,
) -> None:
    """Fails when a trunk is restricted past a branch whose join rule the classification
    snapshot does not hold, as one registered since the snapshot was read: the branch
    would stay standard under a restricted trunk, and take no reader of the trunk once the
    snapshot holds its rule. Its rows decide: the one set to take the trunk's readers is
    restricted with it, and the one set not to is left."""
    world.unread = {B1, B3}
    out = await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "approval", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


@pytest.mark.asyncio
async def test_a_narrowing_reaches_a_branch_registered_from_a_trunk_the_snapshot_holds_restricted(
    world: World,
) -> None:
    """Fails when a trunk is restricted past the branches that take its readers because
    this process's snapshot still holds the trunk restricted, as it was before another
    process opened it: by that snapshot every branch is classified otherwise than the
    trunk and keeps its own readers. B3 and a branch registered from the trunk since
    would stay standard under the trunk just restricted. Their rows decide: both are
    restricted before the trunk, and B1, set not to take the trunk's readers, is left."""
    world.stale = {TRUNK: ("restricted", "approval")}
    world.register(B2)
    world.unread = {B2}
    out = await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "approval", None),
        (B2, "restricted", "approval", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3, B2], [B1])
    assert (world.classes[B1], world.policies[B1]) == ("standard", "approval")


@pytest.mark.asyncio
async def test_a_narrowing_reaches_a_branch_the_snapshot_holds_a_stricter_join_rule_for(
    world: World,
) -> None:
    """Fails when a trunk is restricted past a branch because this process's snapshot
    still holds a stricter join rule for the branch than its rows do, as before another
    process loosened it: B3, which takes the trunk's readers by its rows, would stay
    standard under the trunk just restricted."""
    world.stale = {B3: ("standard", "closed")}
    out = await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "approval", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("branch", "join_policy", "stale", "writes", "applied"),
    [
        (
            B1,
            "closed",
            False,
            [(B3, "standard", "closed", None), (TRUNK, "standard", "closed", None)],
            [B3],
        ),
        (B3, "open", True, [(TRUNK, "standard", "open", None)], []),
    ],
    ids=["a-narrowing", "a-widening-by-a-stale-snapshot"],
)
async def test_a_trunk_call_asks_no_confirm_for_a_branch_whose_entry_is_restricted(
    world: World,
    branch: str,
    join_policy: str,
    stale: bool,
    writes: list[tuple[str, str, str, int | None]],
    applied: list[str],
) -> None:
    """Fails when a join rule change of a standard trunk is refused for the confirm of a
    branch whose entry is restricted, or writes that branch: the call opens nothing, and
    the confirm would name a branch `code.repos` may hide from the caller. A narrowing
    tries the branch whatever the snapshot holds, and a widening where the snapshot still
    holds it standard. Under its claims its rows set it apart from the trunk, so it is
    left as it is and named in `left_unchanged`."""
    world.classes[branch] = "restricted"
    if stale:
        world.stale = {branch: ("standard", "approval")}
    out = await _call(TRUNK, join_policy=join_policy)
    assert branch in world.claimed
    assert world.writes == writes
    assert out.applied_to == applied and branch in out.left_unchanged
    assert (world.classes[branch], world.policies[branch]) == ("restricted", "approval")


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [True, False], ids=["a-stale-snapshot", "a-fresh-snapshot"])
@pytest.mark.parametrize("apart", [TRUNK, B3], ids=["the-trunk-s-entry", "the-branch-s-entry"])
async def test_a_narrowing_reaches_a_branch_where_an_entry_differs_from_its_directory_row(
    world: World, apart: str, stale: bool
) -> None:
    """Fails when a restricted trunk is closed past a branch that takes its readers by its
    rows because the registry entry of the trunk, or of the branch, reads standard while
    its directory row is restricted, as after `namespace.register` restricted the row
    alone, and this process's snapshot holds that namespace standard too: the branch
    would keep a looser join rule under the trunk just closed. The rows read under the
    branch's claims decide, whatever the entry and the snapshot hold."""
    world.classify("restricted")
    world.entries = {apart: "standard"}
    if stale:
        world.stale = {apart: ("standard", "approval")}
    out = await _call(TRUNK, join_policy="closed")
    assert world.writes == [
        (B3, "restricted", "closed", None),
        (TRUNK, "restricted", "closed", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


def _without_directory_row(world: World, ns: str, *, configured: bool) -> None:
    """`ns` has its registry row and no directory row, so the classification snapshot
    holds no join rule for it: an operator's entry (`configured`) that no ingest pass
    has registered, whose registry row is its maintainer's access row and decides
    nothing about its trunk's readers; or a branch added from the page whose
    registration failed at the add."""
    world.rowless.add(ns)
    world.unread.add(ns)
    if configured:
        world.configured.add(ns)
        world.fields[ns] = inheritance.UNDECIDED


_SOURCES = pytest.mark.parametrize(
    "configured", [True, False], ids=["an-operator-s-entry", "a-branch-added-from-the-page"]
)


@pytest.mark.asyncio
@_SOURCES
async def test_a_narrowing_leaves_a_branch_closed_by_its_registry_row_alone(
    world: World, configured: bool
) -> None:
    """Fails when a trunk's narrowing writes a branch that its registry row closes and
    that has no directory row: the entry, as the process holds it, keeps no `closed`, so
    by the entry alone the branch reads as joined by approval, takes the trunk's readers,
    and is written `approval` over `closed`. Its registry row, read under its claims,
    sets it apart: it keeps its own access and readers."""
    _without_directory_row(world, B3, configured=configured)
    world.policies[B3] = "closed"
    out = await _call(TRUNK, classification="restricted")
    assert B3 in world.claimed
    assert world.writes == [(TRUNK, "restricted", "approval", None)]
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])
    assert (world.classes[B3], world.policies[B3]) == ("standard", "closed")
    assert world.first_rows == []


@pytest.mark.asyncio
@_SOURCES
async def test_a_narrowing_writes_a_branch_with_no_directory_row_that_takes_the_trunk_s_readers(
    world: World, configured: bool
) -> None:
    """Fails when a trunk is restricted past a branch that has no directory row and takes
    the trunk's readers by its registry row: an operator's entry that sets no value takes
    the decided one, and a branch added from the page its stored one. The operator's
    entry gets the access in its registry row alone, and the branch added from the page
    its first directory row too."""
    _without_directory_row(world, B3, configured=configured)
    out = await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "approval", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])
    assert world.first_rows == ([] if configured else [(B3, True, "approval")])


def _restricted_by_its_registry_row_alone(world: World, ns: str) -> None:
    """Another process restricted `ns`, which has no directory row: its registry row says
    so, and this process's copy of the registry and its classification snapshot still
    hold it standard."""
    world.rowless.add(ns)
    world.classes[ns] = "restricted"
    world.entries = {ns: "standard"}
    world.stale = {ns: ("standard", "approval")}


@pytest.mark.asyncio
@pytest.mark.parametrize("join_policy", ["closed", "open"], ids=["a-narrowing", "a-widening"])
async def test_a_trunk_call_leaves_a_branch_its_registry_row_alone_restricts(
    world: World, join_policy: str
) -> None:
    """Fails when a join rule change of a standard trunk writes a branch that its live
    registry row restricts, because the entry as this process holds it reads standard
    and the branch has no directory row to say otherwise: the branch would be written
    standard, opened to the trunk's readers with no confirm. The registry row read under
    the branch's claims decides: the branch is classified otherwise than the trunk, so it
    is left as it is."""
    _restricted_by_its_registry_row_alone(world, B3)
    out = await _call(TRUNK, join_policy=join_policy)
    assert B3 in world.claimed
    assert world.writes == [(TRUNK, "standard", join_policy, None)]
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])
    assert (world.classes[B3], world.policies[B3]) == ("restricted", "approval")
    assert world.first_rows == []


@pytest.mark.asyncio
async def test_a_branch_its_registry_row_alone_restricts_is_opened_only_with_its_own_confirm(
    world: World,
) -> None:
    """Fails when a call on a branch that its live registry row restricts, and that this
    process's copy of the registry holds standard, opens it without `confirm`: by a call
    that asks for standard, or by one that changes the join rule alone and writes the
    classification of the stale entry back. The row read under the claims decides: the
    opening asks for the branch's own confirm, and a join rule change keeps the branch
    restricted."""
    _restricted_by_its_registry_row_alone(world, B3)
    with pytest.raises(ValidationError) as e:
        await _call(B3, classification="standard")
    assert e.value.to_detail()["code"] == "CONFIRM_REQUIRED" and world.writes == []
    out = await _call(B3, join_policy="closed")
    assert world.writes == [(B3, "restricted", "closed", inheritance.NO)]
    assert world.first_rows == [(B3, True, "closed")]
    assert (out.previous_classification, out.classification) == ("restricted", "restricted")
    out = await _call(B3, classification="standard", confirm=B3)
    assert world.writes[-1] == (B3, "standard", "closed", None)
    assert out.previous_classification == "restricted"


@pytest.mark.asyncio
async def test_a_call_on_a_branch_keeps_the_closed_join_rule_its_registry_row_alone_holds(
    world: World,
) -> None:
    """Fails when a call that restricts a branch and sets no join rule writes `approval`
    over the `closed` its registry row holds, the branch having no directory row: the
    entry keeps no `closed`, and the rule the call leaves out is the one that stands."""
    _without_directory_row(world, B1, configured=True)
    world.policies[B1] = "closed"
    await _call(B1, classification="restricted")
    assert world.writes == [(B1, "restricted", "closed", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "written"),
    [(False, []), (True, [TRUNK])],
    ids=["before-the-trunk-s-write", "after-it"],
)
async def test_a_trunk_whose_registry_row_alone_changed_after_it_was_read_refuses_the_call(
    world: World, opening: bool, written: list[str]
) -> None:
    """Fails when a trunk call writes a branch although the trunk's registry row changed
    since the call read it, the trunk being an operator's entry with no directory row to
    show the change: B3 would be written with the join rule the call read under a trunk
    another call has closed. Before the trunk's own write the row must be as the call
    read it, and after it as that write left it. Sent again, a narrowing takes the
    `closed` the registry row holds, which the entry does not keep."""
    # The snapshot holds the trunk's join rule, as this process noted it at a change.
    world.rowless.add(TRUNK)
    world.configured.add(TRUNK)
    if opening:
        world.classify("restricted")
    change = {"classification": "standard", "confirm": TRUNK} if opening else {}
    world.on_read = {B3: lambda: world.policies.update({TRUNK: "closed"})}
    with pytest.raises(GrantBusyError) as e:
        await _call(TRUNK, **{"classification": "restricted", **change})
    assert e.value.to_detail()["message"] == (
        f"the access of {quoted_name(TRUNK)} changed while this call ran; send it again"
    )
    assert [ns for ns, *_ in world.writes] == written
    assert world.policies[B3] == "approval" and world.first_rows == []
    if not opening:
        await _call(TRUNK, classification="restricted")
        assert world.writes == [
            (B3, "restricted", "closed", None),
            (TRUNK, "restricted", "closed", None),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["held", "unclaimable", "out-of-time", "cut-at-a-write"])
@pytest.mark.parametrize(
    ("branch", "hidden", "join_policy", "written"),
    [
        (B1, True, "closed", [B3]),
        (B3, False, "closed", []),
        (B3, False, "open", [TRUNK]),
    ],
    ids=["a-hidden-branch-of-a-narrowing", "a-listed-one", "a-listed-one-of-a-widening"],
)
async def test_a_trunk_call_refused_for_a_branch_s_claim_names_the_trunk_alone(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
    branch: str,
    hidden: bool,
    join_policy: str,
    written: list[str],
) -> None:
    """Fails when a trunk call that cannot take a branch's claim, or keep it to the end of
    the branch's change, is refused in the claim's words, which name the branch: the
    caller may hold nothing on it, and the answer of a call that succeeds names only the
    branches `code.repos` lists to the caller. The refusal names the trunk in one text,
    the same for a hidden branch and a listed one, whichever of the claim's refusals it
    was; its detail, its chain and the line the ledger keeps of it hold no branch. Fails
    too when the refusal loses the claim's kind or a mark of it: a busy claim says the
    branch was not changed, and a change cut at a write says it may be in force."""

    async def take(*_a: Any, **_k: Any) -> None:
        if refusal == "unclaimable":
            raise LeaseUnavailable("the lease store did not answer")
        return None  # another change holds the claim past the wait

    async def refuse(org: str, ns: str) -> None:
        """What the claim itself raises for the account of (org, ns)."""
        if refusal in ("held", "unclaimable"):
            async with grant_claims.account_change(org, ns, wait_s=0):
                return
        async with grant_claims._bounded(f"the account {org}/{ns}", 10, 5):
            cut = asyncio.CancelledError()
            cut.write_in_flight = refusal == "cut-at-a-write"  # type: ignore[attr-defined]
            raise TimeoutError from cut

    monkeypatch.setattr(grant_claims, "take", take)
    with pytest.raises((GrantBusyError, BackendUnavailableError)) as claim:
        await refuse(ORG, branch)
    assert branch in str(claim.value)
    world.refusing = {branch: refuse}
    world.hidden = {branch} if hidden else set()
    with pytest.raises((GrantBusyError, BackendUnavailableError)) as e:
        await _call(TRUNK, join_policy=join_policy)
    of_the_change = {"operation": "grant_change", "outcome_unknown": False, "retry_after_s": 1}
    kind, marks = {
        "held": (GrantBusyError, {"retry_after_s": 1}),
        "unclaimable": (BackendUnavailableError, of_the_change),
        "out-of-time": (BackendUnavailableError, of_the_change),
        "cut-at-a-write": (
            BackendUnavailableError,
            {"operation": "grant_change", "outcome_unknown": True, "retry_after_s": 10},
        ),
    }[refusal]
    assert type(e.value) is kind and isinstance(claim.value, kind)
    assert e.value.to_detail() == {
        "code": kind.code,
        "message": (
            f"a branch of {quoted_name(TRUNK)} could not be claimed or changed in time; "
            "send it again"
        ),
        **marks,
    }
    assert e.value.extra == claim.value.extra
    assert e.value.headers() == {"Retry-After": str(marks["retry_after_s"])}
    assert e.value.__cause__ is None and e.value.__suppress_context__
    assert branch not in str(e.value) and branch not in " ".join(bounded_error(e.value))
    assert world.claimed[-1] == branch
    assert [ns for ns, *_ in world.writes] == written


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("removed", "writes"),
    [
        (B3, [(TRUNK, "restricted", "approval", None)]),
        (B1, [(B3, "restricted", "approval", None), (TRUNK, "restricted", "approval", None)]),
    ],
    ids=["one-that-took-the-trunk-s-readers", "one-that-kept-its-own"],
)
async def test_a_branch_removed_since_the_call_found_it_is_skipped(
    world: World, removed: str, writes: list[tuple[str, str, str, int | None]]
) -> None:
    """Fails when a trunk's narrowing is refused because a branch it found was removed
    before the branch's write: the refusal would name the branch, and a removed branch
    has no access left to narrow. The call writes the other branches and the trunk."""
    world.on_read = {TRUNK: lambda: world.removed.add(removed)}
    out = await _call(TRUNK, classification="restricted")
    assert removed in world.claimed
    assert world.writes == writes
    assert out.applied_to == [ns for ns, *_ in writes[:-1]]


@pytest.mark.asyncio
async def test_a_widening_leaves_a_branch_the_snapshot_holds_no_join_rule_for(
    world: World,
) -> None:
    """Fails when an opening writes a branch the classification snapshot cannot decide:
    the trunk's confirm opens only a branch known to take the trunk's readers."""
    world.classify("restricted")
    world.unread = {B3}
    out = await _call(TRUNK, classification="standard", confirm=TRUNK)
    assert [ns for ns, *_ in world.writes] == [TRUNK]
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])


@pytest.mark.asyncio
async def test_a_registry_that_cannot_be_read_under_the_trunk_s_claims_refuses_its_write(
    world: World,
) -> None:
    """Fails when a trunk is written although the registry read under its claims failed:
    the snapshot kept may miss a branch registered since."""
    world.registry_unread = True
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="restricted")
    assert world.writes == [(B3, "restricted", "approval", None)]
    assert world.classes[TRUNK] == "standard"


@pytest.mark.asyncio
async def test_the_answer_and_the_audit_name_only_the_branches_the_listing_shows(
    world: World,
) -> None:
    """Fails when the answer names a branch `code.repos` hides from the caller, whether
    the call left it or wrote it, when the audit row leaves out a branch it wrote, or when
    a reader of the row is named a branch the listing hides from that reader."""
    world.hidden = {B1}
    out = await _call(TRUNK, join_policy="closed")
    assert (out.applied_to, out.left_unchanged) == ([B3], [])
    world.hidden = {B1, B3}
    with request_work.bind(request_work.RequestWork()):
        out = await _call(TRUNK, join_policy="approval")
        stored = json.dumps(
            h.repo_set_access_audit_subject(
                CodeRepoSetAccessInput.model_validate(
                    {"org": ORG, "namespace": TRUNK, "join_policy": "approval"}
                ),
                out.model_dump(mode="json"),
            ),
            sort_keys=True,
        )
    assert (out.applied_to, out.left_unchanged) == ([], [])
    assert world.writes[-1] == (B3, "standard", "approval", None)
    assert json.loads(stored)["applied_to"] == [B3]

    async def read_back() -> str:
        """The row as `audit.list` answers it to the reader `world.hidden` stands for."""
        rows = [("code.repo.set_access", stored)]
        return caller_audit_subject(*rows[0], listed_namespaces=await listed_namespaces(ORG, rows))

    unlisted = json.loads(await read_back())
    assert (unlisted["applied_to"], unlisted["hidden_branches"]) == ([], 1)
    assert B3 not in json.dumps(unlisted)
    world.hidden = set()
    assert await read_back() == stored


@pytest.mark.asyncio
async def test_a_trunk_call_keeps_what_it_does_not_set(world: World) -> None:
    world.policies.update({TRUNK: "closed", B3: "closed"})
    await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", "closed", None),
        (TRUNK, "restricted", "closed", None),
    ]


@pytest.mark.asyncio
async def test_a_branch_change_that_sets_it_apart_stops_it_inheriting(world: World) -> None:
    """Fails when a stricter join policy on an inheriting branch leaves its value on, so
    a later trunk change would hand it the trunk's readers again."""
    out = await _call(B3, join_policy="closed")
    assert world.writes == [(B3, "standard", "closed", inheritance.NO)]
    assert out.inheritance_turned_off is True and out.inherits_trunk_access is False
    # One that keeps it no stricter leaves the value alone.
    world.writes.clear()
    world.fields[B3] = 1
    out = await _call(B3, join_policy="open")
    assert world.writes == [(B3, "standard", "open", None)]
    assert out.inheritance_turned_off is False and out.inherits_trunk_access is True
    # A branch that does not inherit has nothing to turn off.
    out = await _call(B1, join_policy="closed")
    assert world.writes[-1] == (B1, "standard", "closed", None)
    assert out.inheritance_turned_off is False


@pytest.mark.asyncio
async def test_a_restricted_branch_reads_its_own_new_join_policy_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a restricted write leaves this process's snapshot with the old join
    policy: turning the branch's trunk readers on right after loosening it would be
    refused as stricter than its trunk."""
    world.classify("restricted")
    world.policies[B1] = "closed"
    monkeypatch.setattr(nc, "branch_access", BRANCH_ACCESS)
    rules = {ns: (True, False, policy) for ns, policy in world.policies.items()}
    try:
        nc._kept(ORG, rules, None)
        with pytest.raises(ValidationError):
            await _call(B1, inherits_trunk_access=True, dry_run=True)
        await _call(B1, join_policy="approval")
        dry = await _call(B1, inherits_trunk_access=True, dry_run=True)
    finally:
        RESET()
    assert dry.preview is not None and world.writes == [(B1, "restricted", "approval", None)]


@pytest.mark.asyncio
async def test_turning_inheritance_off_and_on_on_a_standard_repository(world: World) -> None:
    out = await _call(B3, inherits_trunk_access=False)
    assert world.writes == [(B3, "standard", "approval", inheritance.NO)]
    assert out.inherits_trunk_access is False and out.preview is None
    await _call(B3, inherits_trunk_access=False)
    assert len(world.writes) == 1  # already off: nothing written
    out = await _call(B1, inherits_trunk_access=True)
    assert world.writes[-1] == (B1, "standard", "approval", inheritance.YES)
    assert out.inherits_trunk_access is True


@pytest.mark.asyncio
async def test_turning_inheritance_off_answers_the_access_it_read_under_its_claim(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer reads the classification snapshot, which turning the value
    off never loads: a dropped snapshot answers no join policy and a standard branch."""
    world.classify("restricted")
    unread = BranchAccess(field=None, classification="standard", join_policy=None, configured=False)
    monkeypatch.setattr(nc, "branch_access", lambda cfg: unread)
    for _ in range(2):  # the write, then the value already off
        out = await _call(B3, inherits_trunk_access=False)
        now = (out.classification, out.join_policy)
        assert now == (out.previous_classification, out.previous_join_policy)
        assert now == ("restricted", "approval")
    assert world.writes == [(B3, "restricted", "approval", inheritance.NO)]


@pytest.mark.asyncio
async def test_a_restricted_branch_takes_its_trunk_readers_through_a_confirmed_preview(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run writes, when it counts a holder the branch already has, or
    when a confirm lands with a hash taken before a grant on the trunk changed."""
    world.classify("restricted")
    world.grants = {
        TRUNK: [
            ("Alice@example.com", "admin"),
            ("bob@example.com", "viewer"),
            ("group:eng", "viewer"),
        ],
        B1: [("alice@example.com", "admin")],
    }
    _signed_in(monkeypatch)
    dry = await _call(B1, inherits_trunk_access=True, dry_run=True)
    assert world.writes == [] and dry.preview is not None
    assert (dry.preview.trunk, dry.preview.direct_grant_holders) == (TRUNK, 1)
    # Without a hash the call answers the dry run too.
    plain = await _call(B1, inherits_trunk_access=True)
    assert plain.preview == dry.preview and world.writes == []
    # A grant on the branch moves the count, never the hash.
    world.grants[B1].append(("bob@example.com", "viewer"))
    again = await _call(B1, inherits_trunk_access=True, dry_run=True)
    assert again.preview is not None and again.preview.direct_grant_holders == 0
    assert again.preview.preview_sha256 == dry.preview.preview_sha256
    # A grant on the trunk moves the hash: the confirm is refused and writes nothing.
    world.grants[TRUNK].append(("carol@example.com", "viewer"))
    with pytest.raises(PreconditionFailedError) as e:
        await _call(B1, inherits_trunk_access=True, preview_sha256=dry.preview.preview_sha256)
    assert e.value.to_detail()["reason"] == "preview_changed" and world.writes == []
    fresh = await _call(B1, inherits_trunk_access=True, dry_run=True)
    assert fresh.preview is not None
    out = await _call(B1, inherits_trunk_access=True, preview_sha256=fresh.preview.preview_sha256)
    assert world.writes == [(B1, "restricted", "approval", inheritance.YES)]
    assert out.inherits_trunk_access is True and out.preview == fresh.preview


@pytest.mark.asyncio
async def test_only_an_org_admin_with_an_own_admin_grant_turns_it_on_when_restricted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.classify("restricted")
    _signed_in(monkeypatch)
    world.org_admin = False
    with pytest.raises(AuthInsufficientError, match="org admin"):
        await _call(B1, inherits_trunk_access=True, dry_run=True)
    world.org_admin, world.own_admin = True, False
    with pytest.raises(AuthInsufficientError, match="admin grant of your own"):
        await _call(B1, inherits_trunk_access=True, dry_run=True)
    # One the restricted gate keeps out is refused in the gate's words.
    _signed_in(monkeypatch, refused=PermissionError("no namespace code-app-1-0 here"))
    world.own_admin = True
    with pytest.raises(AuthInsufficientError, match="no namespace code-app-1-0 here"):
        await _call(B1, inherits_trunk_access=True, dry_run=True)
    assert world.writes == []


def test_a_preview_hash_is_lowercase_hex_or_empty() -> None:
    """Fails when a hash that cannot be one reaches the comparison, which raises on a
    character outside ASCII instead of refusing the confirm."""
    for sent in ("é", "A" * 64, "0" * 63):
        with pytest.raises(InputError):
            CodeRepoSetAccessInput(org=ORG, namespace=B1, preview_sha256=sent)
    assert CodeRepoSetAccessInput(org=ORG, namespace=B1, preview_sha256="0" * 64).preview_sha256


@pytest.mark.asyncio
async def test_the_listing_asks_the_ops_rule_without_marking_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the listing's flag admits a caller the op refuses, reads grants for one
    who is no org admin, or marks the listing the server's when a gate read fails."""
    asked: list[dict[str, Any]] = []
    gate: list[Exception | None] = [None]

    async def restricted_refusal(*_a: Any, **k: Any) -> Exception | None:
        asked.append(k)
        return gate[0]

    monkeypatch.setattr(authz, "restricted_refusal", restricted_refusal)
    auth: Any = SimpleNamespace(subject="alice", org=ORG)
    may = h.may_turn_on_inheritance
    assert await may(auth, ORG, B1) is True
    assert asked == [{"hides_answer": False}]
    world.own_admin = False
    assert await may(auth, ORG, B1) is False
    world.own_admin, gate[0] = True, PermissionError("no namespace code-app-1-0 here")
    assert await may(auth, ORG, B1) is False
    world.org_admin = False
    assert await may(auth, ORG, B1) is False and len(asked) == 3


@pytest.mark.asyncio
async def test_a_preview_past_its_bound_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.classify("restricted")
    world.grants = {
        TRUNK: [(f"p{i}@example.com", "viewer") for i in range(h._PREVIEW_MAX_GRANTS + 1)]
    }
    _signed_in(monkeypatch)
    detail = await _refused(B1, inherits_trunk_access=True, dry_run=True)
    assert detail["reason"] == "preview_too_large" and world.writes == []
