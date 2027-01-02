"""`code.repo.set_access` and branch inheritance: a call on a trunk gives every branch that
takes its readers the same access and leaves the others alone, in an order that leaves a
branch narrower than its trunk when it stops part-way; a branch change that sets it apart
stops it taking them; and turning them on again is refused where the gate would not read
the branch through its trunk, and confirmed through a preview on a restricted repository."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import authz, grant_claims
from server.code.api.models_repos import CodeRepoSetAccessInput, CodeRepoSetAccessOutput
from server.code.app import repo_admin as h
from server.code.app import repos as repos_app
from server.code.app.audit_names import listed_namespaces
from server.code.app.index import inheritance_decide, maintainers, registry
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.inheritance import BranchAccess
from server.code.store.index import code_repo_audience
from server.core import request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GrantBusyError,
    LoomServerError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.leases import LeaseUnavailable
from server.core.listed_names import quoted_name
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.api.models_grants import WithheldTarget
from server.identity.app import direct_roles
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc
from server.observability.event_args import bounded_error
from tests.unit.claims_fake import MemoryClaims
from tests.unit.principals import acting_as, principal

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
    access, as its registry row and its directory row both store it; `directory` the
    access a namespace's directory row stores where that differs from its registry row's,
    until a write of the namespace's access leaves both with the access written;
    `rowless` the namespaces that have no directory row, whose first one a write records
    in `first_rows`; `configured` the operator's entries, the others being added from the
    page; `unregistered` the operator's entries that have no registry row until a write
    stores one; `grants` its live grants; `events` the registry writes, reads and maintainer
    syncs in order; `hidden` the branches `code.repos` hides from the caller; `on_read`
    what another call changes once a namespace's directory row has been read; `branches`
    the trunk's branches as the registry lists them; `unresolved` those of them that
    resolve to no entry; `registry_unread` which of a call's registry reads fails, the one
    `at the call` or the one a trunk's write makes `under the claims`; `unread` the namespaces
    whose join rule the classification snapshot does not hold; `stale` the classification
    and join rule the snapshot still holds for a namespace whose rows another process has
    changed since; `entries` the classification of a namespace's entry, as this process
    holds it, where it differs from its rows; `claimed` the namespaces whose account claim a write
    asked for, in order; `held` the namespaces whose account claim a call holds;
    `refusing` what asking for a namespace's account claim raises; `removed` the branches
    whose registry row is gone; `steps` the schedule that runs several calls one step at
    a time (`_Steps`), none for a call run alone; `own_reads` how many times a caller's
    own admin grant was read; `writers` the writer each registry write names, in order."""

    classes: dict[str, str] = field(
        default_factory=lambda: dict.fromkeys((TRUNK, B1, B3), "standard")
    )
    policies: dict[str, str] = field(
        default_factory=lambda: {TRUNK: "approval", B1: "approval", B3: "approval"}
    )
    fields: dict[str, int] = field(default_factory=lambda: {TRUNK: 2, B1: 0, B3: 1})
    directory: dict[str, tuple[str, str]] = field(default_factory=dict)
    grants: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    writes: list[tuple[str, str, str, int | None]] = field(default_factory=list)
    writers: list[str] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    hidden: set[str] = field(default_factory=set)
    on_read: dict[str, Callable[[], object]] = field(default_factory=dict)
    branches: list[str] = field(default_factory=lambda: [B1, B3])
    unresolved: set[str] = field(default_factory=set)
    registry_unread: str = ""
    unread: set[str] = field(default_factory=set)
    stale: dict[str, tuple[str, str]] = field(default_factory=dict)
    entries: dict[str, str] = field(default_factory=dict)
    claimed: list[str] = field(default_factory=list)
    held: set[str] = field(default_factory=set)
    steps: Any = None
    refusing: dict[str, Callable[[str, str], Awaitable[None]]] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    rowless: set[str] = field(default_factory=set)
    first_rows: list[tuple[str, bool, str]] = field(default_factory=list)
    configured: set[str] = field(default_factory=set)
    unregistered: set[str] = field(default_factory=set)
    fail_on: str = ""
    org_admin: bool = True
    own_admin: bool = True
    own_reads: int = 0

    def classify(self, classification: str) -> None:
        self.classes = dict.fromkeys(self.classes, classification)

    def restricted(self, ns: str) -> bool:
        """Whether `ns` stands restricted: by its registry row or by its directory row."""
        return "restricted" in (self.classes[ns], self.directory.get(ns, ("", ""))[0])

    async def step(self, waits_for: str = "") -> None:
        """Where a schedule decides which call goes on: before a call takes the account
        claim of `waits_for`, which it cannot while another holds it, and before it
        writes a registry row."""
        if self.steps is not None:
            await self.steps.park(waits_for)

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
    async def accounts_claimed(org: str, names: list[str]) -> Any:
        """The account claims of `names`, taken in order of name as `grant_claims` takes
        them, each once no other call holds it."""
        taken: list[str] = []
        try:
            for ns in sorted(set(names)):
                w.claimed.append(ns)
                if ns in w.refusing:
                    await w.refusing[ns](org, ns)
                await w.step(waits_for=ns)
                assert ns not in w.held
                w.held.add(ns)
                taken.append(ns)
            yield
        finally:
            w.held.difference_update(taken)

    def account_claimed(org: str, ns: str, **_k: Any) -> Any:
        return accounts_claimed(org, [ns])

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    async def live_row(cfg: Any, ch: Any = None) -> dict[str, Any] | None:
        if cfg.namespace in w.removed:
            raise ValidationError(f"{cfg.namespace} was removed", code="NOT_A_REPO")
        if cfg.namespace in w.unregistered:
            return None
        return {
            "active": True,
            "classification": w.classes[cfg.namespace],
            "join_policy": w.policies[cfg.namespace],
            "inherits_trunk_access": w.fields[cfg.namespace],
        }

    async def directory_row(_ch: Any, _org: str, ns: str) -> dict[str, Any] | None:
        classification, policy = w.directory.get(ns, (w.classes[ns], w.policies[ns]))
        row = {"classification": classification, "join_policy": policy, "kind": "code"}
        if ns in w.on_read:
            w.on_read.pop(ns)()
        return None if ns in w.rowless else row

    async def first_row(_ch: Any, *, namespace: str, restricted: bool, join_policy: str, **_k: Any):
        w.first_rows.append((namespace, restricted, join_policy))
        w.rowless.discard(namespace)

    async def refresh(*_a: Any, **_k: Any) -> list[Any]:
        w.events.append("refresh")
        return []

    async def read_registry(*under_claims: Any, **_k: Any) -> bool:
        w.events.append("read")
        return w.registry_unread != ("under the claims" if under_claims else "at the call")

    async def sync(_org: str, ns: str, **_k: Any) -> None:
        w.events.append(("sync", ns))

    async def upsert(
        cfg: Any, *, classification: str, join_policy: str, created_by: str, **k: Any
    ) -> None:
        if w.fail_on == cfg.namespace:
            raise BackendUnavailableError("the registry write failed")
        await w.step()
        value = k.get("inherits_trunk_access")
        w.writes.append((cfg.namespace, classification, join_policy, value))
        w.writers.append(created_by)
        w.events.append(("write", cfg.namespace))
        w.classes[cfg.namespace], w.policies[cfg.namespace] = classification, join_policy
        w.directory.pop(cfg.namespace, None)
        w.unregistered.discard(cfg.namespace)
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
        w.own_reads += 1
        return w.own_admin

    async def listing_gates(_auth: Any, _org: str, names: Any) -> dict[str, bool | None]:
        return {ns: None if ns in w.hidden else True for ns in names}

    monkeypatch.setattr(h, "account_change", account_claimed)
    monkeypatch.setattr(h, "accounts_change", accounts_claimed)
    monkeypatch.setattr(h, "admins_change", claimed)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(h, "_directory_row", directory_row)
    monkeypatch.setattr(h, "_write_directory_access", none)
    monkeypatch.setattr(registry, "insert_first_row", first_row)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", read_registry)
    monkeypatch.setattr(reg, "live_row", live_row)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda org, ns: None if ns in w.unresolved else w.cfg(ns)
    )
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
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: w.org_admin)
    monkeypatch.setattr(authz, "may_act_in_org", lambda auth, org: True)
    # No repository names an audience until a test stores one (`audiences`).
    monkeypatch.setattr(code_repo_audience, "read_one", none)
    return w


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`alice` of ORG calls on her own token, which `current_auth()` and `caller_in()` both
    read, and the restricted gate lets her through (`_refusing`)."""
    _refusing(monkeypatch, None)
    with acting_as(principal("writer", org=ORG, subject="alice", service_account=False)):
        yield


def _refusing(monkeypatch: pytest.MonkeyPatch, refused: Exception | None) -> None:
    """The restricted gate answers `refused` for every caller (None: it lets them in)."""

    async def restricted_refusal(*_a: Any, **_k: Any) -> Exception | None:
        return refused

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
        "read",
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
async def test_a_narrowing_keeps_a_branch_closed_by_its_registry_row_alone(
    world: World, configured: bool
) -> None:
    """Fails when a trunk's restriction writes `approval` over `closed` on a branch that
    its registry row closes and that has no directory row: the entry, as the process
    holds it, keeps no `closed`, so by the entry alone the branch reads as joined by
    approval and takes the trunk's readers. Its registry row, read under its claims,
    closes it. An operator's entry that sets no value holds no under the stricter rule
    and keeps its own access and readers. A branch added from the page holds yes, so the
    restriction reaches it, and its registry row and its first directory row keep
    `closed`."""
    _without_directory_row(world, B3, configured=configured)
    world.policies[B3] = "closed"
    out = await _call(TRUNK, classification="restricted")
    assert B3 in world.claimed
    trunk = (TRUNK, "restricted", "approval", None)
    if configured:
        assert world.writes == [trunk]
        assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])
        assert (world.classes[B3], world.first_rows) == ("standard", [])
    else:
        assert world.writes == [(B3, "restricted", "closed", None), trunk]
        assert (out.applied_to, out.left_unchanged) == ([B3], [B1])
        assert world.first_rows == [(B3, True, "closed")]
    assert world.policies[B3] == "closed"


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
    entry keeps no `closed`, and the rule the call leaves out is the one that stands.
    Fails too when the answer names another previous join rule than that one."""
    _without_directory_row(world, B1, configured=True)
    world.policies[B1] = "closed"
    out = await _call(B1, classification="restricted")
    assert world.writes == [(B1, "restricted", "closed", None)]
    assert (out.previous_join_policy, out.join_policy) == ("closed", "closed")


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
    world.registry_unread = "under the claims"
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
        return caller_audit_subject(
            *rows[0], org=ORG, listed_namespaces=await listed_namespaces(ORG, rows)
        )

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
        nc._kept(ORG, rules, None, time.monotonic())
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
@pytest.mark.parametrize("turned", ["off", "on"])
@pytest.mark.parametrize(
    ("registry_row", "directory_row", "stored"),
    [
        (("standard", "approval"), ("restricted", "approval"), ("restricted", "approval")),
        (("standard", "open"), ("standard", "approval"), ("standard", "approval")),
        (("restricted", "approval"), ("standard", "approval"), ("restricted", "approval")),
        (("standard", "approval"), ("standard", "open"), ("standard", "approval")),
        (("restricted", "approval"), ("standard", "open"), ("restricted", "approval")),
        (("standard", "open"), ("restricted", "open"), ("restricted", "approval")),
        (("standard", "approval"), ("standard", "approval"), ("standard", "approval")),
    ],
    ids=[
        "its-directory-row-alone-restricts",
        "its-directory-row-alone-holds-the-stricter-rule",
        "its-registry-row-alone-restricts",
        "its-registry-row-alone-holds-the-stricter-rule",
        "its-registry-row-alone-restricts-and-holds-the-stricter-rule",
        "its-directory-row-restricts-under-open",
        "both-rows-hold-one-access",
    ],
)
async def test_a_value_write_stores_the_strictest_access_of_the_branch_s_two_rows(
    world: World,
    turned: str,
    registry_row: tuple[str, str],
    directory_row: tuple[str, str],
    stored: tuple[str, str],
) -> None:
    """Fails when a change of the value alone writes the registry row with the access
    that row stored, or with the directory row's join rule where the registry row holds
    the stricter one: the registry row is then the newer of the two, so it would say a
    wider access than one of the rows held. Turned off, or on (through a confirmed
    preview where the branch stands restricted), the row is stored restricted where
    either row says so, under the stricter of the two rows' join rules, and never `open`
    where restricted. The call answers the access the branch stands with: restricted
    where either row says so, under the directory row's join rule. A branch whose rows
    hold one access is written with it."""
    ns, value = (B3, inheritance.NO) if turned == "off" else (B1, inheritance.YES)
    world.classes[ns], world.policies[ns] = registry_row
    world.directory[ns] = directory_row
    # The classification snapshot: restricted where the entry or the directory row is,
    # under the directory row's join rule (`nc.branch_access`).
    by_either = "restricted" if "restricted" in (registry_row[0], directory_row[0]) else "standard"
    world.stale[ns] = (by_either, directory_row[1])
    world.classes[TRUNK] = stored[0]
    sent: dict[str, str] = {}
    if turned == "on" and stored[0] == "restricted":
        shown = await _call(ns, inherits_trunk_access=True)
        assert shown.preview is not None and world.writes == []
        sent = {"preview_sha256": shown.preview.preview_sha256}
    out = await _call(ns, inherits_trunk_access=turned == "on", **sent)
    assert world.writes == [(ns, *stored, value)]
    assert (out.classification, out.join_policy) == (by_either, directory_row[1])


@pytest.mark.asyncio
async def test_a_value_write_gives_an_entry_with_no_registry_row_its_own_join_rule(
    world: World,
) -> None:
    """Fails when a change of the value writes the first registry row of an operator's
    entry under the `open` its directory row holds. With no registry row the entry's
    configuration stands for it, joined by approval where the entry is not public, and
    the write stores the stricter of the two rules. The call answers the access the
    branch stands with, under the directory row's join rule."""
    world.configured.add(B3)
    world.unregistered.add(B3)
    world.directory[B3] = ("standard", "open")
    out = await _call(B3, inherits_trunk_access=False)
    assert world.writes == [(B3, "standard", "approval", inheritance.NO)]
    assert (out.classification, out.join_policy) == ("standard", "open")


def _rows_written_apart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> dict[tuple[str, str], int]:
    """The world's two rows of a namespace, each written by its own statement as the
    stores write them: a directory write stores its access in `directory`, and a registry
    write leaves the directory row holding what it held. Returns when each row was last
    written, as the count of the row writes up to it, by (row, namespace)."""
    written: dict[tuple[str, str], int] = {}
    registry_write = reg.upsert_access

    def note(row: str, ns: str) -> None:
        written[row, ns] = max(written.values(), default=0) + 1

    async def directory(_ch: Any, cfg: Any, _row: Any, changes: dict[str, Any]) -> None:
        world.directory[cfg.namespace] = (changes["classification"], changes["join_policy"])
        note("directory", cfg.namespace)

    async def registry_row(cfg: Any, **access: Any) -> None:
        ns = cfg.namespace
        held = world.directory.get(ns, (world.classes[ns], world.policies[ns]))
        await registry_write(cfg, **access)
        if held != (world.classes[ns], world.policies[ns]):
            world.directory[ns] = held
        note("registry", ns)

    monkeypatch.setattr(h, "_write_directory_access", directory)
    monkeypatch.setattr(reg, "upsert_access", registry_row)
    return written


class _RegistrarRows:
    """The world's two rows of one namespace as the registrar reads them, each with the
    time of its last write (`_rows_written_apart`), and the directory rows it writes."""

    FIRST = datetime(2026, 1, 1)

    def __init__(self, world: World, written: dict[tuple[str, str], int], ns: str) -> None:
        self.world, self.written, self.ns = world, written, ns
        self.inserted: list[dict[str, Any]] = []

    def _at(self, row: str) -> datetime:
        return self.FIRST + timedelta(seconds=self.written.get((row, self.ns), 0))

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        w, ns = self.world, self.ns
        if "loom.code_repos" in sql:
            return {
                "active": True,
                "classification": w.classes[ns],
                "join_policy": w.policies[ns],
                "updated_at": self._at("registry"),
            }
        classification, policy = w.directory.get(ns, (w.classes[ns], w.policies[ns]))
        return {
            "org": ORG,
            "namespace": ns,
            "kind": "code",
            "classification": classification,
            "join_policy": policy,
            "updated_at": self._at("directory"),
        }

    async def insert(self, _table: str, rows: list[dict[str, Any]], **_k: Any) -> None:
        self.inserted.extend(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("then_on", [False, True], ids=["turned-off", "turned-off-then-on"])
async def test_a_value_write_keeps_a_branch_its_directory_row_alone_restricts(
    world: World, monkeypatch: pytest.MonkeyPatch, then_on: bool
) -> None:
    """Fails when a change of the value writes an operator entry's registry row standard
    over a directory row that alone restricts the branch: that row is then the newer of
    the two, which the registrar follows. A restriction of the trunk writes
    the branch's directory row and fails before its registry row. Sent again, it finds
    the branch classified otherwise than the trunk it read, leaves it and restricts the
    trunk. The value is then turned off, and on again through a confirmed preview: each
    write stores the branch restricted, as it stands by both rows, in its registry row
    alone, and the registrar's pass leaves the directory row as it is."""
    written = _rows_written_apart(world, monkeypatch)
    world.configured.add(B3)
    world.fail_on = B3
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, classification="restricted")
    world.fail_on = ""
    assert (world.directory[B3], world.classes[B3]) == (("restricted", "approval"), "standard")
    again = await _call(TRUNK, classification="restricted")
    assert (again.applied_to, again.left_unchanged) == ([], [B1, B3])
    assert world.classes[TRUNK] == "restricted"
    world.stale[B3] = world.directory[B3]  # the classification snapshot reads the directory row
    restricted_at = written["directory", B3]
    await _call(B3, inherits_trunk_access=False)
    values = [inheritance.NO]
    if then_on:
        shown = await _call(B3, inherits_trunk_access=True)
        assert shown.preview is not None
        await _call(B3, inherits_trunk_access=True, preview_sha256=shown.preview.preview_sha256)
        values.append(inheritance.YES)
    assert written["directory", B3] == restricted_at, "a value write wrote the directory row"
    rows = _RegistrarRows(world, written, B3)
    # The entry as a process lists it after the value's write: under its access row.
    listed = dataclasses.replace(world.cfg(B3), access_source="registry")
    registry.reset_for_tests()
    try:
        await registry.ensure_registered(listed, ch=rows, sync=False)
        assert (ORG, B3) in registry._DONE, "the registrar's pass did not run to its end"
    finally:
        registry.reset_for_tests()
    assert rows.inserted == [], "the registrar widened the directory row"
    assert world.restricted(B3) and world.classes[B3] == "restricted"
    assert world.writes[1:] == [(B3, "restricted", "approval", value) for value in values]


@pytest.mark.asyncio
@pytest.mark.usefixtures("signed_in")
async def test_a_restricted_branch_takes_its_trunk_readers_through_a_confirmed_preview(
    world: World,
) -> None:
    """Fails when the dry run writes, when it counts a holder the branch already has, when
    a confirm lands with a hash taken before a grant on the trunk changed, or when the
    confirmed write names anyone but the caller as its writer."""
    world.classify("restricted")
    world.grants = {
        TRUNK: [
            ("Alice@example.com", "admin"),
            ("bob@example.com", "viewer"),
            ("group:eng", "viewer"),
        ],
        B1: [("alice@example.com", "admin")],
    }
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
    assert world.writers == ["alice"]
    assert out.inherits_trunk_access is True and out.preview == fresh.preview


@pytest.mark.asyncio
@pytest.mark.usefixtures("signed_in")
async def test_only_an_org_admin_with_an_own_admin_grant_turns_it_on_when_restricted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.classify("restricted")
    world.org_admin = False
    with pytest.raises(AuthInsufficientError, match="org admin"):
        await _call(B1, inherits_trunk_access=True, dry_run=True)
    world.org_admin, world.own_admin = True, False
    with pytest.raises(AuthInsufficientError, match="admin grant of your own"):
        await _call(B1, inherits_trunk_access=True, dry_run=True)
    # One the restricted gate keeps out is refused in the gate's words.
    _refusing(monkeypatch, PermissionError("no namespace code-app-1-0 here"))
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
    auth: Any = SimpleNamespace(subject="alice", org=ORG, wields_platform_admin=False)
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
@pytest.mark.usefixtures("signed_in")
async def test_a_preview_past_its_bound_is_refused(world: World) -> None:
    world.classify("restricted")
    world.grants = {
        TRUNK: [(f"p{i}@example.com", "viewer") for i in range(h._PREVIEW_MAX_GRANTS + 1)]
    }
    detail = await _refused(B1, inherits_trunk_access=True, dry_run=True)
    assert detail["reason"] == "preview_too_large" and world.writes == []


# The call a step is of, by its place in `_Steps.play`. An access change writes its rows
# in a task of its own, which takes the context of the call's task.
_CALL: ContextVar[int] = ContextVar("stepped_call")


class _Steps:
    """Several calls run as tasks, one step at a time. A step ends where its call asks
    for an account claim or is about to write a registry row (`World.step`), and a call
    that asks for a claim another call holds cannot go on until it is released."""

    def __init__(self, world: World) -> None:
        self.world = world
        # Each parked call's turn, and the claim it waits for ("": none).
        self.parked: dict[int, tuple[asyncio.Future[None], str]] = {}
        self.moved = asyncio.Event()

    async def park(self, waits_for: str) -> None:
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.parked[_CALL.get()] = (turn, waits_for)
        self.moved.set()
        await turn

    async def _answer(self, place: int, call: Callable[[], Awaitable[Any]]) -> Any:
        _CALL.set(place)
        await self.park("")
        try:
            return await call()
        except LoomServerError as e:
            return e

    async def play(
        self, calls: Sequence[Callable[[], Awaitable[Any]]], first: list[int]
    ) -> tuple[list[Any], list[list[int]]]:
        """Run `calls` to their ends: the steps `first` names, by call, then at each
        step the first call that can go on. Answers what each call answered (a refusal as
        raised), and every order that leaves this one after `first`."""
        tasks: list[asyncio.Task[Any]] = []
        for i, call in enumerate(calls):
            self.moved.clear()
            task = asyncio.ensure_future(self._answer(i, call))
            task.add_done_callback(lambda _task: self.moved.set())
            tasks.append(task)
            await self.moved.wait()
        taken: list[int] = []
        others: list[list[int]] = []
        while not all(task.done() for task in tasks):
            able = sorted(i for i, (_, ns) in self.parked.items() if ns not in self.world.held)
            assert able, "the calls wait on each other's claims"
            if len(taken) < len(first):
                goes = first[len(taken)]
            else:
                goes = able[0]
                others += [[*taken, i] for i in able[1:]]
            taken.append(goes)
            turn, _ = self.parked.pop(goes)
            self.moved.clear()
            turn.set_result(None)
            await self.moved.wait()
        return [task.result() for task in tasks], others


async def _orders(
    world: World,
    setup: Callable[[World], object],
    calls: Sequence[Callable[[], Awaitable[Any]]],
) -> AsyncIterator[list[Any]]:
    """`calls` run at once in every order of their steps (`_Steps`), each run on the
    world `setup` makes: what the calls answered, after each run."""
    todo: list[list[int]] = [[]]
    while todo:
        first = todo.pop()
        vars(world).update(vars(World()))
        setup(world)
        world.steps = _Steps(world)
        answers, others = await world.steps.play(calls, first)
        world.steps = None
        todo += others
        assert not world.held
        yield answers


def _left_wider(world: World, ns: str) -> bool:
    """Whether the branch `ns` is set to take its trunk's readers and stands standard,
    whatever its join rule, under the trunk restricted, each by its two rows."""
    return (
        world.fields[ns] == inheritance.YES and not world.restricted(ns) and world.restricted(TRUNK)
    )


_BRANCHES_CHANGED = (
    f"the branches of {quoted_name(TRUNK)} changed while this call ran; send it again"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("join_policy", ["closed", "open"], ids=["a-narrowing", "a-widening"])
async def test_a_listed_branch_that_resolves_to_no_entry_refuses_the_call(
    world: World, join_policy: str
) -> None:
    """Fails when a trunk call passes over a branch it listed because the branch resolves
    to no entry, as where another task's registry read replaced this process's snapshot
    after the listing: a narrowing would write the trunk with that branch left as it was,
    since its read under the trunk's claims finds the branch among those listed. The call
    refuses before any claim and names no branch."""
    world.unresolved = {B3}
    with pytest.raises(GrantBusyError) as e:
        await _call(TRUNK, join_policy=join_policy)
    assert e.value.to_detail()["message"] == _BRANCHES_CHANGED
    assert world.writes == [] and world.claimed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "change"),
    [
        (TRUNK, {"classification": "restricted"}),
        (B3, {"join_policy": "closed"}),
        (B3, {"inherits_trunk_access": False}),
    ],
    ids=["on-a-trunk", "on-a-branch", "of-a-branch-s-value"],
)
async def test_a_registry_that_cannot_be_read_at_the_call_refuses_it(
    world: World, namespace: str, change: dict[str, Any]
) -> None:
    """Fails when an access call goes on with the registry snapshot a failed read kept:
    the entry, its trunk and its branches would be those of an older read."""
    world.registry_unread = "at the call"
    with pytest.raises(GrantBusyError) as e:
        await _call(namespace, **change)
    assert e.value.to_detail()["message"] == (
        "the self-service registry cannot be read; retry shortly"
    )
    assert world.writes == [] and world.claimed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [TRUNK, B3], ids=["the-trunk-s-entry", "the-branch-s-entry"])
async def test_a_trunk_call_decides_by_the_rows_where_an_entry_is_restricted_over_standard_rows(
    world: World, stale: str
) -> None:
    """Fails when a trunk call reads an entry as restricted from this process's copy of
    the registry while both of its rows say standard, as after another process opened
    it. For the trunk, the call would fill in `restricted`, leave each standard branch as
    classified otherwise and write the trunk restricted, a classification no row held
    and the caller did not send. For a branch, a narrowing would leave it as it is under
    the trunk it narrows. The rows decide: the join rule changes on the branch that takes
    the trunk's readers and on the trunk, and both stay standard."""
    world.entries = {stale: "restricted"}
    out = await _call(TRUNK, join_policy="closed")
    assert world.writes == [(B3, "standard", "closed", None), (TRUNK, "standard", "closed", None)]
    assert (out.previous_classification, out.classification) == ("standard", "standard")
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


@pytest.mark.asyncio
async def test_a_call_on_a_branch_keeps_the_classification_its_rows_hold(world: World) -> None:
    """Fails when a join rule change on a branch writes the classification of this
    process's copy of its entry, restricted while both rows say standard: the branch
    would be restricted by a call that did not ask for it."""
    world.entries = {B3: "restricted"}
    out = await _call(B3, join_policy="open")
    assert world.writes == [(B3, "standard", "open", None)]
    assert (out.previous_classification, out.classification) == ("standard", "standard")


@pytest.mark.asyncio
async def test_each_write_of_a_repository_s_access_holds_the_trunk_s_account_claim(
    world: World,
) -> None:
    """Fails when a write of a trunk call, a call on a branch or a branch that starts
    taking its trunk's readers does not hold the trunk's account claim, taken before the
    branch's own as `accounts_change` orders them by name: a write of the trunk could
    land between what the write read of the trunk and its own write. A branch that stops
    taking them reads nothing of the trunk and holds its own claim alone."""
    await _call(TRUNK, join_policy="closed")
    assert world.claimed == [TRUNK, B3, TRUNK, B1, TRUNK]
    world.claimed.clear()
    await _call(B1, join_policy="open")
    assert world.claimed == [TRUNK, B1]
    world.claimed.clear()
    await _call(B1, inherits_trunk_access=True)
    assert world.claimed == [TRUNK, B1] and world.fields[B1] == inheritance.YES
    world.claimed.clear()
    await _call(B1, inherits_trunk_access=False)
    assert world.claimed == [B1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy", ["approval", "closed"], ids=["the-trunk-s-join-rule", "a-stricter-join-rule"]
)
async def test_a_narrowing_refuses_where_a_branch_it_left_was_opened_before_the_trunk_s_write(
    world: World, policy: str
) -> None:
    """Fails when a restriction writes the trunk although a branch it tried and left,
    restricted then, was opened since by another call and is set to take the trunk's
    readers, with the trunk's join rule or a stricter one: the branch would stand
    standard under the trunk restricted, with a call that answered success. The trunk's
    write reads each branch again under the trunk's claims and refuses, naming no
    branch. Sent again, the call restricts the branch first, which keeps a stricter
    rule."""
    world.classes[B3], world.policies[B3] = "restricted", policy
    world.on_read = {B3: lambda: world.classes.update({B3: "standard"})}
    with pytest.raises(GrantBusyError) as e:
        await _call(TRUNK, classification="restricted")
    assert e.value.to_detail()["message"] == _BRANCHES_CHANGED
    assert world.writes == [] and world.classes[TRUNK] == "standard"
    out = await _call(TRUNK, classification="restricted")
    assert world.writes == [
        (B3, "restricted", policy, None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


@pytest.mark.asyncio
async def test_a_restriction_reaches_a_branch_a_refused_tightening_left_under_a_stricter_rule(
    world: World,
) -> None:
    """Fails when a restriction leaves a branch standard because its join rule is
    stricter than the trunk's, although the branch is set to take the trunk's readers: a
    tightening of the trunk's rule that failed at the trunk's write leaves the branch
    so, and it would stand standard under the trunk restricted, which neither call sent
    again changes. The restriction restricts the branch, which keeps its `closed` rule
    and its value, and the answer and the audit row name it as changed."""
    world.fail_on = TRUNK
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, join_policy="closed")
    assert world.writes == [(B3, "standard", "closed", None)]
    world.fail_on = ""
    with request_work.bind(request_work.RequestWork()):
        out = await _call(TRUNK, classification="restricted")
        noted = request_work.audit_notes()
    assert world.writes[1:] == [
        (B3, "restricted", "closed", None),
        (TRUNK, "restricted", "approval", None),
    ]
    assert (out.applied_to, out.left_unchanged, noted["applied_to"]) == ([B3], [B1], [B3])
    assert world.fields[B3] == inheritance.YES and not _left_wider(world, B3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trunk", "branch", "sent", "written"),
    [
        ("open", "approval", "closed", "closed"),
        ("open", "approval", "approval", "approval"),
        ("open", "closed", "approval", "closed"),
        ("approval", "closed", None, "closed"),
    ],
    ids=["a-stricter-rule-sent", "its-own-rule-sent", "a-looser-rule-sent", "no-rule-sent"],
)
async def test_a_branch_a_restriction_reaches_under_a_stricter_rule_keeps_the_stricter_of_the_two(
    world: World, trunk: str, branch: str, sent: str | None, written: str
) -> None:
    """Fails when a restriction gives a branch it reaches under a stricter join rule a
    looser rule than its own, or leaves it one looser than the rule written to the
    trunk: restricted, it keeps its own rule where that is the stricter, else takes the
    trunk's, and is never `open`."""
    world.policies.update({TRUNK: trunk, B3: branch})
    change = {"classification": "restricted"} | ({"join_policy": sent} if sent else {})
    out = await _call(TRUNK, **change)
    assert world.writes == [
        (B3, "restricted", written, None),
        (TRUNK, "restricted", sent or trunk, None),
    ]
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "apart"),
    [
        ({"classification": "restricted"}, "a-value-off"),
        ({"classification": "restricted"}, "an-operator-entry-that-sets-none"),
        ({"join_policy": "closed"}, "a-value-on"),
    ],
    ids=["a-restriction-and-a-value-off", "and-an-entry-that-sets-none", "a-tightening"],
)
async def test_a_narrowing_leaves_a_branch_under_a_stricter_rule_that_it_does_not_reach(
    world: World, change: dict[str, str], apart: str
) -> None:
    """Fails when a trunk's narrowing writes a branch whose join rule is stricter than
    the trunk's and that a restriction does not reach: one set not to take the trunk's
    readers, an operator's entry that sets no value, which holds no under a stricter
    rule, and, for a change of the join rule alone, any branch. Each keeps its own
    access and is named in `left_unchanged`."""
    world.policies[B3] = "closed"
    if apart == "a-value-off":
        world.fields[B3] = inheritance.NO
    elif apart == "an-operator-entry-that-sets-none":
        world.configured.add(B3)
        world.fields[B3] = inheritance.UNDECIDED
    out = await _call(TRUNK, **change)
    assert [ns for ns, *_ in world.writes] == [TRUNK]
    assert (out.applied_to, out.left_unchanged) == ([], [B1, B3])
    assert (world.classes[B3], world.policies[B3]) == ("standard", "closed")


@pytest.mark.asyncio
async def test_an_opening_and_a_restriction_of_one_trunk_leave_no_branch_wider_in_any_order(
    world: World,
) -> None:
    """Fails when, in some order of their steps, a call that opens a restricted trunk
    and one that restricts it leave the branch that takes the trunk's readers standard
    under the trunk restricted: the opening writes the branch after the restriction
    tried it and left it, and the restriction then writes the trunk. Every write holds
    the trunk's account claim and the restriction's trunk write reads the branches
    again, so it refuses there and, sent again, restricts the branch first. Fails too
    when the branch that keeps its own readers is written, or the calls wait on each
    other's claims."""
    opening = partial(_call, TRUNK, classification="standard", confirm=TRUNK)
    restriction = partial(_call, TRUNK, classification="restricted")
    orders = read_again = 0
    async for opened, restricted in _orders(
        world, lambda w: w.classify("restricted"), [opening, restriction]
    ):
        orders += 1
        for answer in (opened, restricted):
            assert isinstance(answer, GrantBusyError | CodeRepoSetAccessOutput), answer
        assert not _left_wider(world, B3)
        assert B1 not in [ns for ns, *_ in world.writes]
        if isinstance(restricted, GrantBusyError):
            read_again += restricted.to_detail()["message"] == _BRANCHES_CHANGED
            await restriction()
            assert (world.classes[TRUNK], world.classes[B3]) == ("restricted", "restricted")
    assert orders > 10 and read_again


@pytest.mark.asyncio
async def test_two_narrowings_of_one_trunk_leave_no_branch_with_a_wider_access_in_any_order(
    world: World,
) -> None:
    """Fails when a restriction and a stricter join rule sent at once for one trunk leave
    the branch that takes the trunk's readers, by its rows, with another access than the
    trunk's, or when both answer success with the trunk holding one call's access and
    the branch the other's. One of two calls that read the trunk before either wrote it
    is refused. The branch it wrote before that stays narrower than the trunk was. Fails
    too when the branch, closed by the one call and then left by the restriction for its
    stricter rule, stands standard and set to take the readers of the trunk restricted:
    the restriction restricts it, with the `closed` rule it holds."""
    restriction = partial(_call, TRUNK, classification="restricted")
    closing = partial(_call, TRUNK, join_policy="closed")
    orders = kept_closed = 0
    async for answers in _orders(world, lambda w: None, [restriction, closing]):
        orders += 1
        for answer in answers:
            assert isinstance(answer, GrantBusyError | CodeRepoSetAccessOutput), answer
        assert not _left_wider(world, B3), world.writes
        trunk, branch = world.access(world.cfg(TRUNK)), world.access(world.cfg(B3))
        if inheritance.inherits(branch, trunk):
            assert (branch.classification, branch.join_policy) == (
                trunk.classification,
                trunk.join_policy,
            )
        if all(isinstance(answer, CodeRepoSetAccessOutput) for answer in answers):
            assert (world.classes[TRUNK], world.policies[TRUNK]) == ("restricted", "closed")
            assert (world.classes[B3], world.policies[B3]) == ("restricted", "closed")
        assert (world.classes[B1], world.policies[B1]) == ("standard", "approval")
        kept_closed += (B3, "restricted", "closed", None) in world.writes and (
            world.policies[TRUNK] == "approval"
        )
    assert orders > 10 and kept_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "restricted_by", ["both-rows", "its-directory-row-alone", "its-registry-row-alone"]
)
async def test_a_branch_s_own_opening_and_its_trunk_s_restriction_leave_it_apart_or_restricted(
    world: World, restricted_by: str
) -> None:
    """Fails when, in some order of their steps, a confirmed opening of a restricted
    branch by a call of its own and a restriction of its standard trunk leave the branch
    standard and still set to take the readers of the trunk restricted: the opening read
    the trunk standard, the restriction wrote the trunk, and the opening wrote the
    branch. The opening holds the trunk's account claim and reads the trunk's rows under
    it. So it lands before the trunk's write, which then refuses or finds the branch
    restricted again, or after it, and then stops the branch taking the trunk's
    readers. The branch is restricted by both of its rows, or by one alone while the
    other says standard, as after `namespace.register` restricted the directory row or
    an opening stopped before its registry row: either row restricts it for both
    calls."""

    def setup(w: World) -> None:
        if restricted_by == "its-directory-row-alone":
            w.directory[B3] = ("restricted", "approval")
        else:
            w.classes[B3] = "restricted"
        if restricted_by == "its-registry-row-alone":
            w.directory[B3] = ("standard", "approval")

    opening = partial(_call, B3, classification="standard", confirm=B3)
    restriction = partial(_call, TRUNK, classification="restricted")
    orders = apart = 0
    async for opened, restricted in _orders(world, setup, [opening, restriction]):
        orders += 1
        assert isinstance(opened, CodeRepoSetAccessOutput), opened
        assert isinstance(restricted, GrantBusyError | CodeRepoSetAccessOutput), restricted
        assert not _left_wider(world, B3)
        assert opened.inheritance_turned_off == (world.fields[B3] == inheritance.NO)
        apart += opened.inheritance_turned_off
    assert orders > 5 and apart


@pytest.mark.asyncio
async def test_a_branch_set_to_take_its_trunk_s_readers_is_not_left_standard_under_a_restriction(
    world: World,
) -> None:
    """Fails when, in some order of their steps, a call that has a standard branch take
    its trunk's readers and a restriction of the trunk leave the branch standard and
    taking the readers of the trunk restricted: the restriction tried the branch while
    it kept its own readers, and wrote the trunk before the branch's value landed. The
    value is written under the trunk's account claim, by the trunk's rows read there: the
    restriction's trunk write then refuses, or the value is refused for a branch
    classified otherwise than its trunk."""
    turning_on = partial(_call, B1, inherits_trunk_access=True)
    restriction = partial(_call, TRUNK, classification="restricted")
    orders = refused = 0
    async for turned_on, restricted in _orders(world, lambda w: None, [turning_on, restriction]):
        orders += 1
        assert isinstance(turned_on, ValidationError | CodeRepoSetAccessOutput), turned_on
        assert isinstance(restricted, GrantBusyError | CodeRepoSetAccessOutput), restricted
        assert not _left_wider(world, B1) and not _left_wider(world, B3)
        refused += isinstance(turned_on, ValidationError)
    assert orders > 5 and refused


def _own_claims(monkeypatch: pytest.MonkeyPatch, take: Any) -> None:
    """The handler's claims are `grant_claims`' own, each lease taken by `take`."""
    monkeypatch.setattr(grant_claims, "take", take)
    for name in ("account_change", "accounts_change", "admins_change"):
        monkeypatch.setattr(h, name, getattr(grant_claims, name))


class _Registry:
    """The world's registry rows as the refresher's store reads and decides a branch's;
    the trunk's row is read through `reg.live_row`, which the world answers."""

    def __init__(self, world: World) -> None:
        self.world = world

    async def code_repo_row(self, _org: str, ns: str) -> dict[str, Any]:
        w = self.world
        return {
            "namespace": ns,
            "active": ns not in w.removed,
            "classification": w.classes[ns],
            "inherits_trunk_access": w.fields[ns],
        }

    async def decide_inheritance(self, row: dict[str, Any], value: int) -> bool:
        await self.world.step()
        self.world.fields[row["namespace"]] = value
        return True


def _refresher_reads_the_world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresher's decision reads the world's directory rows and writes no audit
    event."""

    async def directory_row(org: str, ns: str, **_k: Any) -> dict[str, Any] | None:
        return await h._directory_row(None, org, ns)

    async def emitted(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(inheritance_decide, "namespace_row", directory_row)
    monkeypatch.setattr(inheritance_decide.audit, "emit", emitted)


@pytest.mark.asyncio
async def test_the_refresher_s_decision_and_a_restriction_leave_no_branch_wider_in_any_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in some order of their steps, the refresher's decision of an undecided
    branch (`inheritance_decide._decide`, with the claims it takes itself) and a
    restriction of the trunk leave the branch standard and set to take the readers of
    the trunk restricted: the restriction tried the branch while it was undecided and
    left it, and the yes landed beside the trunk's write. Both take the trunk's account
    claim through `grant_claims`, over leases held in process memory. A yes that lands
    before the trunk's write is read by that write, which refuses and, sent again,
    restricts the branch. A decision that finds a claim held waits for no writer and
    leaves the branch to a later pass, which decides no by the trunk's rows, read under
    its claim, whatever classification its copy of the trunk's entry still holds."""
    claims = MemoryClaims()

    async def take(name: str, *, wait_s: float = 0.0, **_k: Any) -> Any:
        # An account claim is a step, and one asked for with no wait is tried once.
        if name.startswith("account:"):
            await world.step(waits_for=name if wait_s > 0 else "")
        return await claims.take(name)

    def setup(w: World) -> None:
        w.held = claims.held  # the schedule reads the claims held
        w.branches = [B1]
        w.fields[B1] = inheritance.UNDECIDED

    _own_claims(monkeypatch, take)
    _refresher_reads_the_world(monkeypatch)
    setup(world)
    # The entries as the refresher's pass listed them: the trunk standard.
    decide = partial(inheritance_decide._decide, _Registry(world), world.cfg(B1), world.cfg(TRUNK))
    restriction = partial(_call, TRUNK, classification="restricted")
    orders = left = read_again = 0
    async for decided, restricted in _orders(world, setup, [partial(decide, None), restriction]):
        orders += 1
        assert isinstance(restricted, GrantBusyError | CodeRepoSetAccessOutput), restricted
        assert decided == (world.fields[B1] != inheritance.UNDECIDED)
        assert not _left_wider(world, B1), world.writes
        if isinstance(restricted, GrantBusyError):
            read_again += restricted.to_detail()["message"] == _BRANCHES_CHANGED
            await restriction()
        assert world.restricted(TRUNK)
        if not decided:
            left += 1
            assert await decide(None) == 1 and world.fields[B1] == inheritance.NO
        assert world.restricted(B1) == (world.fields[B1] == inheritance.YES)
        assert not claims.held
    assert orders > 10 and left and read_again


@pytest.mark.asyncio
async def test_the_refresher_decides_no_under_a_trunk_its_registry_row_alone_restricts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresher decides yes for an undecided branch of a trunk that stands
    restricted: its pass listed the trunk standard, a restriction of the trunk landed,
    and an opening stopped by an error between the trunk's directory row and its registry
    row. The directory row and the pass's copy of the entry then say standard, and the
    registry row restricted. The refresher reads that row under the trunk's claim, so
    either row restricts the trunk for it as for an access change."""
    _own_claims(monkeypatch, MemoryClaims().take)
    _refresher_reads_the_world(monkeypatch)
    world.branches = [B1]
    world.fields[B1] = inheritance.UNDECIDED
    listed = world.cfg(B1), world.cfg(TRUNK)  # as the pass listed them: the trunk standard
    restricted = await _call(TRUNK, classification="restricted")
    assert (restricted.applied_to, restricted.left_unchanged) == ([], [B1])
    world.fail_on = TRUNK
    with pytest.raises(BackendUnavailableError):
        await _call(TRUNK, classification="standard", confirm=TRUNK)
    world.directory[TRUNK] = ("standard", "approval")  # the opening's directory row landed
    assert listed[1].classification == "standard" and world.restricted(TRUNK)
    assert await inheritance_decide._decide(_Registry(world), *listed, None) == 1
    assert world.fields[B1] == inheritance.NO and not _left_wider(world, B1)


def _unanswered_write() -> tuple[Callable[..., Awaitable[Any]], asyncio.Event, list[Any]]:
    """A write that is sent and never answered, the event set once it is sent, and the
    task that sent it. A cancel that cuts it carries the mark the client puts on the
    cancel of a write statement whose attempt had started."""
    sent = asyncio.Event()
    senders: list[Any] = []

    async def unanswered(*_a: Any, **_k: Any) -> None:
        senders.append(asyncio.current_task())
        sent.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as e:
            e.write_in_flight = True  # type: ignore[attr-defined]
            raise

    return unanswered, sent, senders


def _unanswered_registry_write(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, list[Any]]:
    """The registry write of an access change, sent and never answered
    (`_unanswered_write`)."""
    unanswered, sent, senders = _unanswered_write()
    monkeypatch.setattr(reg, "upsert_access", unanswered)
    return sent, senders


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["at-the-claims-end", "by-a-stop", "by-the-worker-s-stop"])
async def test_the_refresher_s_decision_cut_off_at_its_write_leaves_its_claims_to_expire(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when the refresher's decision of an undecided branch, cut off at its write,
    releases a claim it holds: the statement may still land. It is cut at the end of its
    claims' time, by a stop that does not wait for the write, or by a stop of the worker,
    which waits for the write to the end of the claims' time. A restriction of the trunk
    started meanwhile would read the branch undecided, leave it and restrict the trunk,
    and the yes would land after: the branch standard and set to take the readers of a
    restricted trunk. Both claims are left to expire, so the restriction answers
    GRANT_BUSY and writes nothing. Fails too when a decision cut at the claims' end is
    not left for a later pass, or a stop does not stop the worker."""
    claims = MemoryClaims()
    _own_claims(monkeypatch, claims.take)
    _refresher_reads_the_world(monkeypatch)
    world.branches = [B1]
    world.fields[B1] = inheritance.UNDECIDED
    registry: Any = _Registry(world)
    registry.decide_inheritance, sent, senders = _unanswered_write()
    with monkeypatch.context() as short:
        if cut != "by-a-stop":
            # The claims' end half a second after the first take.
            short.setattr(grant_claims, "TTL_S", 2 * grant_claims._STATEMENT_S + 0.5)
        if cut == "at-the-claims-end":
            short.setattr(grant_claims, "CHANGE_S", 0.05)  # the change's bound
        decision = asyncio.create_task(
            inheritance_decide._decide(registry, world.cfg(B1), world.cfg(TRUNK), None)
        )
        try:
            await asyncio.wait_for(sent.wait(), 30)
            if cut == "by-a-stop":
                senders[0].cancel()  # the server stops without waiting for the answer
            elif cut == "by-the-worker-s-stop":
                decision.cancel()
            (answer,) = await asyncio.wait_for(asyncio.gather(decision, return_exceptions=True), 30)
        finally:
            decision.cancel()
    both = {grant_claims._account(ORG, ns)[0] for ns in (TRUNK, B1)}
    assert claims.held == set(claims.taken) == both
    if cut == "at-the-claims-end":
        assert answer == 0
    else:
        assert isinstance(answer, asyncio.CancelledError)
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="restricted")
    assert world.writes == [] and not world.restricted(TRUNK)
    world.fields[B1] = inheritance.YES  # the statement lands
    assert not _left_wider(world, B1)
    assert claims.held == set(claims.taken)


@pytest.mark.asyncio
async def test_a_decision_that_lands_after_the_change_s_bound_is_in_force_with_no_audit_event(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresher's decision whose write outlasts the bound of its change
    is cut, or is counted and named in an audit event as a decision whose outcome the
    pass knows. The write runs to its end within the claims, so the value is in force
    and the claims are released. The pass is refused as a change cut off at a write: it
    answers 0 and emits no event. The next pass reads the branch decided and writes
    nothing."""
    claims = MemoryClaims()
    _own_claims(monkeypatch, claims.take)
    _refresher_reads_the_world(monkeypatch)
    events: list[str] = []

    async def emitted(event: str, **_k: Any) -> str:
        events.append(event)
        return ""

    monkeypatch.setattr(inheritance_decide.audit, "emit", emitted)
    world.branches = [B1]
    world.fields[B1] = inheritance.UNDECIDED
    store: Any = _Registry(world)
    decided = store.decide_inheritance
    writes = 0

    async def slow(row: dict[str, Any], value: int) -> bool:
        nonlocal writes
        writes += 1
        await asyncio.sleep(0.3)  # past the change's bound, inside the claims
        return await decided(row, value)

    store.decide_inheritance = slow
    listed = world.cfg(B1), world.cfg(TRUNK)
    with monkeypatch.context() as short:
        short.setattr(grant_claims, "CHANGE_S", 0.05)
        assert await inheritance_decide._decide(store, *listed, None) == 0
    assert world.fields[B1] == inheritance.YES and events == []
    assert claims.taken and not claims.held
    assert await inheritance_decide._decide(store, *listed, None) == 0
    assert writes == 1 and events == []


_CUT_AT_A_WRITE = {
    "code": BackendUnavailableError.code,
    "operation": "grant_change",
    "outcome_unknown": True,
    "retry_after_s": 10,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["at-the-claims-end", "by-a-stop"])
@pytest.mark.parametrize(
    ("namespace", "change"),
    [(B3, {"classification": "standard", "confirm": B3}), (B1, {"inherits_trunk_access": True})],
    ids=["a-branch-s-own-opening", "a-branch-set-to-take-its-trunk-s-readers"],
)
async def test_an_access_write_cut_off_leaves_its_claims_to_expire(
    world: World, monkeypatch: pytest.MonkeyPatch, namespace: str, change: dict[str, Any], cut: str
) -> None:
    """Fails when an access change whose registry write is cut off, at the end of its
    claims' time or by a stop that does not wait for it, releases a claim it holds: the
    insert may still land. A restriction of the trunk started meanwhile would read the
    branch as its registry row still holds it, restricted or set not to take the trunk's
    readers, leave it and restrict the trunk, and the insert would land after: the
    branch standard and set to take the readers of a restricted trunk. Every claim is
    left to expire, so the restriction answers GRANT_BUSY and writes nothing. Fails too
    when the change cut at the claims' end loses the marks of a change cut at a write."""
    world.classes[B3] = "restricted"
    claims = MemoryClaims()
    _own_claims(monkeypatch, claims.take)
    written = reg.upsert_access
    sent, senders = _unanswered_registry_write(monkeypatch)
    with monkeypatch.context() as short:
        if cut == "at-the-claims-end":
            # The change's bound, then the claims' end half a second after the first take.
            short.setattr(grant_claims, "CHANGE_S", 0.05)
            short.setattr(grant_claims, "TTL_S", 2 * grant_claims._STATEMENT_S + 0.5)
        call = asyncio.create_task(_call(namespace, **change))
        await asyncio.wait_for(sent.wait(), 30)
        if cut == "by-a-stop":
            senders[0].cancel()  # the server stops without waiting for the insert's answer
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 30)
        else:
            with pytest.raises(BackendUnavailableError) as e:
                await asyncio.wait_for(call, 30)
            detail = e.value.to_detail()
            assert "was cut off at a write and may be in force" in detail.pop("message")
            assert detail == _CUT_AT_A_WRITE
    assert claims.held == set(claims.taken)
    assert grant_claims._account(ORG, TRUNK)[0] in claims.held
    monkeypatch.setattr(reg, "upsert_access", written)
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    with pytest.raises(GrantBusyError):
        await _call(TRUNK, classification="restricted")
    assert world.writes == [] and not world.restricted(TRUNK)
    assert claims.held == set(claims.taken)


@pytest.mark.asyncio
async def test_an_access_write_that_outlasts_the_change_s_bound_runs_to_its_end(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bound of an access change cuts a registry write its claims still
    cover: the directory row would hold the new access and the registry row the old one,
    with the claims released. The write runs to its end. The call is then refused with
    the marks of a change cut off at a write, since its rows hold the new access, and
    its claims, whose write ended inside them, are released."""
    claims = MemoryClaims()
    _own_claims(monkeypatch, claims.take)
    written = reg.upsert_access

    async def slow(*a: Any, **k: Any) -> None:
        await asyncio.sleep(0.3)  # past the change's bound, inside the claims
        await written(*a, **k)

    monkeypatch.setattr(reg, "upsert_access", slow)
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.05)
    with pytest.raises(BackendUnavailableError) as e:
        await _call(B1, join_policy="open")
    detail = e.value.to_detail()
    assert "was cut off at a write and may be in force" in detail.pop("message")
    assert detail == _CUT_AT_A_WRITE
    assert world.writes == [(B1, "standard", "open", None)]
    assert claims.taken and not claims.held


@pytest.mark.asyncio
async def test_a_branch_s_own_opening_is_set_apart_by_the_trunk_s_rows(world: World) -> None:
    """Fails when a confirmed opening of a branch under a restricted trunk leaves the
    branch set to take the trunk's readers because this process's classification
    snapshot still holds the trunk standard, as before another process restricted it:
    the branch would take the trunk's readers again when the trunk is opened, with no
    call of its own. The trunk's rows, read under its account claim, set it apart."""
    world.classify("restricted")
    world.stale = {TRUNK: ("standard", "approval")}
    out = await _call(B3, classification="standard", confirm=B3)
    assert world.writes == [(B3, "standard", "approval", inheritance.NO)]
    assert out.inheritance_turned_off is True and world.claimed == [TRUNK, B3]


@pytest.mark.asyncio
async def test_turning_inheritance_on_decides_by_both_entries_rows_under_their_claims(
    world: World,
) -> None:
    """Fails when a branch is set to take its trunk's readers by this process's
    classification snapshot alone, which holds the access as it was before another
    process changed it. A standard branch would take the readers of a trunk restricted
    since. A branch restricted since, with its trunk, would take them with no preview
    confirmed. The rows read under the two account claims decide: the first is refused,
    and the second is answered its preview and nothing is written."""
    world.classes[TRUNK] = "restricted"
    world.stale = {TRUNK: ("standard", "approval")}
    detail = await _refused(B1, inherits_trunk_access=True)
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "classification")
    assert world.writes == [] and world.claimed == [TRUNK, B1]
    world.classify("restricted")
    world.stale = {TRUNK: ("standard", "approval"), B1: ("standard", "approval")}
    out = await _call(B1, inherits_trunk_access=True)
    assert out.preview is not None and out.preview.trunk == TRUNK
    assert out.inherits_trunk_access is False and world.writes == []
    confirmed = await _call(
        B1, inherits_trunk_access=True, preview_sha256=out.preview.preview_sha256
    )
    assert world.writes == [(B1, "restricted", "approval", inheritance.YES)]
    assert confirmed.preview == out.preview


# ── audience grants ───────────────────────────────────────────────────────


@dataclass
class Audiences:
    """The stored audience grants by namespace, each write with the row it replaced (also
    in the world's `events`), and the counts and withheld rows a dry run reads."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    writes: list[tuple[dict[str, Any], dict[str, Any] | None]] = field(default_factory=list)
    counted: list[str] = field(default_factory=list)
    lapses: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = field(default_factory=list)

    def store(self, ns: str, grants: list[str]) -> None:
        from server.code.store.index import code_repo_audience as store

        self.rows[ns] = store.new_row(ORG, ns, grants, source="op", generation=0, digest="")


@pytest.fixture
def audiences(world: World, monkeypatch: pytest.MonkeyPatch) -> Audiences:
    from server.code.api.models_repos import RepoAudienceCounts
    from server.code.app import repo_audience
    from server.code.store.index import code_repo_audience as store
    from server.core import grant_cache

    a = Audiences()

    async def read_one(_org: str, ns: str) -> dict[str, Any] | None:
        return a.rows.get(ns)

    async def write(row: dict[str, Any], *, held: dict[str, Any] | None) -> None:
        a.writes.append((row, held))
        a.rows[row["namespace"]] = row
        world.events.append(("audience", row["namespace"]))

    async def counts(_org: str, ns: str, branches: Any) -> RepoAudienceCounts:
        a.counted.append(ns)
        return RepoAudienceCounts(namespaces=[ns, *branches], chunks=40, files=4, rows=2)

    async def withheld(_org: str, ns: str, change: Any) -> tuple[list[WithheldTarget], bool]:
        a.lapses.append((ns, change.old, change.new))
        return [WithheldTarget(namespace="notes", rows=3)], False

    async def changed(*_a: Any, **_k: Any) -> None:
        return None

    class _Directory:
        async def trunk_of(self, _org: str, ns: str) -> str:
            return TRUNK if ns == B3 and world.fields[B3] == 1 else ""

        async def is_restricted(self, _org: str, ns: str) -> bool:
            return world.classes[ns] == "restricted"

    monkeypatch.setattr(store, "read_one", read_one)
    monkeypatch.setattr(store, "write", write)
    monkeypatch.setattr(repo_audience, "counts", counts)
    monkeypatch.setattr(repo_audience, "withheld", withheld)
    monkeypatch.setattr(repo_audience, "directory", lambda: _Directory())
    monkeypatch.setattr(grant_cache, "changed", changed)
    return a


@pytest.mark.asyncio
async def test_a_trunk_s_audience_grants_reach_the_branches_that_take_its_readers(
    world: World, audiences: Audiences
) -> None:
    """Fails when a maintainer's group on a standard trunk is not stored as theirs, when
    the access changes with it, or when the answer does not name the branch that reads the
    trunk's grants and the branch that keeps its own."""
    with request_work.bind(request_work.RequestWork()):
        out = await _call(TRUNK, audience_grants=["Group:Eng"])
        notes = request_work.audit_notes()
    assert (out.audience_grants, out.previous_audience_grants) == (["group:eng"], [])
    assert out.audience_grants_source == "op" and out.audience_preview is None
    assert (out.applied_to, out.left_unchanged) == ([B3], [B1])
    assert (out.classification, out.join_policy) == ("standard", "approval")
    assert world.writes == []  # the access stays as it stands
    ((row, held),) = audiences.writes
    assert (row["audience_grants"], row["source"], held) == (["group:eng"], "op", None)
    assert notes["applied_to"] == [B3]
    # the same list again writes nothing
    again = await _call(TRUNK, audience_grants=["group:eng"])
    assert len(audiences.writes) == 1 and again.applied_to == [] and again.left_unchanged == [B1]


@pytest.mark.asyncio
async def test_each_audience_refusal_names_its_reason_and_writes_nothing(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await _refused(B3, audience_grants=["group:eng"]))["reason"] == (
        "audience_grants_inherited"
    )
    assert (await _refused(TRUNK, audience_grants=["everyone"]))["reason"] == (
        "audience_grants_everyone"
    )
    assert (await _refused(TRUNK, audience_grants=["eng"]))["reason"] == (
        "audience_grants_spelling"
    )
    detail = await _refused(TRUNK, audience_grants=["group:eng"], inherits_trunk_access=True)
    assert detail["reason"] == "inherit_alone"
    detail = await _refused(TRUNK, audience_grants=["group:eng"], classification="standard")
    assert detail["reason"] == "audience_alone"
    world.classify("restricted")
    assert (await _refused(TRUNK, audience_grants=["public"]))["reason"] == (
        "public_grant_restricted"
    )
    owned = dataclasses.replace(world.cfg(TRUNK), audience_grants=("group:eng",))
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: owned)
    with pytest.raises(PreconditionFailedError) as e:
        await _call(TRUNK, audience_grants=[])
    detail = e.value.to_detail()
    assert (detail["reason"], detail["entry"]) == ("audience_grants_entry_owned", f"{ORG}/{TRUNK}")
    assert audiences.writes == [] and world.writes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("signed_in")
async def test_only_an_org_admin_with_a_direct_grant_names_a_group_on_a_restricted_repository(
    world: World, audiences: Audiences
) -> None:
    """Fails when a group is added to a restricted repository by anyone but an org admin
    with an admin grant of their own on it, or when that grant is read for a call it
    cannot decide: a caller who is no org admin, or a removal."""
    world.classify("restricted")
    for org_admin, own_admin, reads in ((False, True, 0), (True, False, 1)):
        world.org_admin, world.own_admin, world.own_reads = org_admin, own_admin, 0
        with pytest.raises(AuthInsufficientError):
            await _call(TRUNK, audience_grants=["group:eng"])
        assert world.own_reads == reads
    assert audiences.writes == []
    world.org_admin, world.own_admin = True, True
    out = await _call(TRUNK, audience_grants=["group:eng"])
    assert out.audience_grants == ["group:eng"]
    # a removal needs nothing past the gate
    world.org_admin, world.own_reads = False, 0
    assert (await _call(TRUNK, audience_grants=[])).audience_grants == []
    assert world.own_reads == 0
    assert [row["audience_grants"] for row, _ in audiences.writes] == [["group:eng"], []]


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_grants_on", "signed_in")
async def test_public_is_added_by_an_org_admin_through_a_confirmed_dry_run(
    world: World, audiences: Audiences
) -> None:
    """Fails when `public` is stored without the hash of a dry run taken again, by
    anyone but an org admin, or when a stale hash is taken."""
    world.org_admin = False
    with pytest.raises(AuthInsufficientError):
        await _call(TRUNK, audience_grants=["public"])
    world.org_admin = True
    world.grants = {TRUNK: [("dana@example.com", "admin")]}
    shown = await _call(TRUNK, audience_grants=["group:eng", "public"])
    assert audiences.writes == [] and shown.audience_grants == []
    preview = shown.audience_preview
    assert preview is not None and len(preview.preview_sha256) == 64
    assert (preview.namespaces, preview.chunks, preview.rows) == ([TRUNK, B3], 40, 2)
    # the rows the change would withhold, as the removals that lapse estimate them
    assert (preview.withheld, preview.withheld_truncated) == (
        [WithheldTarget(namespace="notes", rows=3)],
        False,
    )
    assert audiences.lapses == [(TRUNK, (), ("group:eng", "public"))]
    # the repository's grants changed since the dry run: refused before any count
    world.grants[TRUNK].append(("eve@example.com", "viewer"))
    audiences.counted.clear()
    with pytest.raises(PreconditionFailedError) as e:
        await _call(
            TRUNK, audience_grants=["group:eng", "public"], preview_sha256=preview.preview_sha256
        )
    assert e.value.to_detail()["reason"] == "preview_changed" and audiences.writes == []
    assert audiences.counted == []
    sent = {"org": ORG, "namespace": TRUNK, "audience_grants": ["group:eng", "public"]}
    again = await _call(TRUNK, audience_grants=["group:eng", "public"], dry_run=True)
    assert again.audience_preview is not None and audiences.writes == []
    # the audit row of a dry run names the list it previewed, beside the one it left
    previewed = h.repo_set_access_audit_subject(
        CodeRepoSetAccessInput.model_validate({**sent, "dry_run": True}),
        again.model_dump(mode="json"),
    )
    assert previewed["audience_grants"] == {
        "requested": ["group:eng", "public"],
        "from": [],
        "to": [],
        "source": "",
    }
    assert previewed["counts"] == {"chunks": 40, "files": 4, "rows": 2}
    out = await _call(
        TRUNK,
        audience_grants=["group:eng", "public"],
        preview_sha256=again.audience_preview.preview_sha256,
    )
    assert out.audience_grants == ["group:eng", "public"] and out.audience_applied is not None
    assert out.audience_applied.chunks == 40 and out.audience_preview is None
    # a group on a standard repository needs no dry run
    assert (await _call(TRUNK, audience_grants=["group:ops"])).audience_preview is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("signed_in")
async def test_public_is_refused_while_the_org_s_public_grants_are_off(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `public` is added or answered a dry run while the org's public grants
    are off, when a caller who is no org admin is told the switch rather than its own
    refusal, or when a list that keeps a stored `public`, or removes it, is refused."""
    from server.core import public_grants

    async def off(org: str) -> bool:
        return False

    monkeypatch.setattr(public_grants, "_enabled", off)
    world.org_admin = False
    with pytest.raises(AuthInsufficientError) as e:
        await _call(TRUNK, audience_grants=["public"])
    assert e.value.to_detail().get("reason") is None
    world.org_admin = True
    for sent in ({}, {"dry_run": True}):
        with pytest.raises(AuthInsufficientError) as e:
            await _call(TRUNK, audience_grants=["group:eng", "public"], **sent)
        assert (e.value.status_code, e.value.to_detail()["reason"]) == (403, "public_grants_off")
    assert audiences.writes == [] and audiences.counted == []
    # a `public` stored while they were on stays through an edit, and is removed as any grant
    audiences.store(TRUNK, ["public"])
    kept = await _call(TRUNK, audience_grants=["public", "group:ops"])
    assert kept.audience_grants == ["group:ops", "public"] and kept.audience_preview is None
    assert (await _call(TRUNK, audience_grants=[])).audience_grants == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_grants_on")
async def test_the_counts_name_only_the_branches_the_listing_shows(
    world: World, audiences: Audiences
) -> None:
    """Fails when a dry run's or a confirm's counts name a branch `code.repos` hides from
    the caller, which `applied_to` in the same answer leaves out; their totals still
    count it."""
    world.hidden = {B3}
    shown = await _call(TRUNK, audience_grants=["public"])
    preview = shown.audience_preview
    assert preview is not None and (preview.namespaces, preview.chunks) == ([TRUNK], 40)
    out = await _call(TRUNK, audience_grants=["public"], preview_sha256=preview.preview_sha256)
    applied = out.audience_applied
    assert applied is not None and (applied.namespaces, applied.chunks) == ([TRUNK], 40)
    assert out.applied_to == [] and audiences.counted == [TRUNK, TRUNK]


@pytest.mark.asyncio
async def test_a_restriction_drops_public_first_and_keeps_the_groups(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a restriction keeps `public` or drops a group, or writes the directory
    or the registry row before it drops `public`; or when a later call on the restricted
    repository, an opening included, keeps `public` another restriction left stored (a
    previous build's, an operator entry's, a call cut short), or rewrites a row that
    holds no `public`."""

    async def directory_write(_ch: Any, cfg: Any, *_a: Any) -> None:
        world.events.append(("directory", cfg.namespace))

    monkeypatch.setattr(h, "_write_directory_access", directory_write)
    audiences.store(TRUNK, ["group:eng", "public"])
    held = audiences.rows[TRUNK]
    out = await _call(TRUNK, classification="restricted")
    assert out.classification == "restricted"
    ((row, replaced),) = [(r, h_) for r, h_ in audiences.writes if r["namespace"] == TRUNK]
    assert row["audience_grants"] == ["group:eng"] and replaced == held
    order = [("audience", TRUNK), ("directory", TRUNK), ("write", TRUNK)]
    assert [e for e in world.events if e in order] == order
    # a call on the restricted repository writes no row that holds no `public`
    await _call(TRUNK, join_policy="approval")
    assert len(audiences.writes) == 1
    # `public` left stored by another restriction goes at the next call, an opening too
    for change in ({"join_policy": "closed"}, {"classification": "standard", "confirm": TRUNK}):
        audiences.store(TRUNK, ["group:eng", "public"])
        await _call(TRUNK, **change)
        assert audiences.rows[TRUNK]["audience_grants"] == ["group:eng"]
    assert len(audiences.writes) == 3 and world.classes[TRUNK] == "standard"


def test_no_key_is_named_preview_hash() -> None:
    from server.code.api.models_repos import CodeRepoSetAccessOutput

    def names(model: Any) -> set[str]:
        out: set[str] = set()
        for name, info in model.model_fields.items():
            out.add(name)
            inner = getattr(info.annotation, "__args__", (info.annotation,))
            for arg in inner:
                if isinstance(arg, type) and hasattr(arg, "model_fields"):
                    out |= names(arg)
        return out

    assert "preview_hash" not in names(CodeRepoSetAccessInput)
    assert "preview_hash" not in names(CodeRepoSetAccessOutput)


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_grants_on")
async def test_keyed_audience_retry_keeps_retained_public_write_and_skips_first_public_preview(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a keyed first-`public` preview stores its listing or becomes a write on
    retry after an intervening edit makes the repository `public`, or when a keyed edit
    that retains `public` fails to store its replay answer and a later retry undoes a
    subsequent audience edit."""
    from server.core import idempotency
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import _common, gates, post_rows

    _signed_in(monkeypatch)
    world.org_admin = True
    op = OPERATIONS_BY_NAME["code.repo.set_access"]
    target = gates.Target(org=ORG, namespace=TRUNK, named_namespace=TRUNK, register_namespace=TRUNK)
    stored: dict[str, tuple[str, idempotency.CacheHit]] = {}

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        entry = stored.get(key)
        if entry is None:
            return idempotency.CacheResult(hit=None, conflict=False)
        saved_hash, answer = entry
        if saved_hash != body_hash:
            return idempotency.CacheResult(hit=None, conflict=True)
        return idempotency.CacheResult(hit=answer, conflict=False)

    async def _store(
        *,
        idempotency_key: str,
        body_hash: str,
        status_code: int,
        response_body: Any,
        response_headers: dict[str, str],
        **_kw: Any,
    ) -> None:
        stored[idempotency_key] = (
            body_hash,
            idempotency.CacheHit(
                status_code=status_code, body=response_body, headers=response_headers
            ),
        )

    async def _noop_audit(**_kw: Any) -> None:
        return None

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(idempotency, "store", _store)
    monkeypatch.setattr(_common, "emit_op_audit", _noop_audit)

    async def send(key: str, grants: list[str]) -> tuple[gates.Replay, dict[str, Any]]:
        inp = CodeRepoSetAccessInput(org=ORG, namespace=TRUNK, audience_grants=grants)
        with request_work.bind(request_work.RequestWork()):
            replay = await gates.idempotency_check(op, None, target, key, inp, transport="http")
            if replay.conflict:
                return replay, {}
            if replay.hit is not None:
                return replay, replay.hit.body
            out = await h.handle_code_repo_set_access(inp)
            body = out.model_dump(mode="json")
            await post_rows.post_handler_rows(
                op,
                transport="http",
                request_id="req-1",
                org=ORG,
                namespace=TRUNK,
                agent="tester",
                actor="tester",
                input_obj=inp,
                elapsed_ms=1,
                response_body=body,
                idem=(replay.scope, replay.body_hash),
                replay_headers={},
            )
            return replay, body

    # 1. First-public preview: handler returns a preview without writing and stores only a
    # body-less preview marker (no listing/counts), so retrying the same key runs again as
    # a preview — even after an intervening edit makes the repository `public`.
    audiences.store(TRUNK, ["group:one"])
    r1, b1 = await send("k-first-public", ["public", "group:two"])
    assert r1.hit is None and b1["audience_preview"] is not None
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:one"]
    assert len(stored) == 1
    ((_, marker),) = stored.values()
    assert marker.body == {} and idempotency.is_preview_only(marker)

    r2, b2 = await send("k-first-public", ["public", "group:two"])
    assert r2.hit is None and b2["audience_preview"] is not None
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:one"]

    # Intervening edit makes the repository public with `group:three`; retrying the
    # preview key stays read-only and does not overwrite `group:three` with `group:two`.
    audiences.store(TRUNK, ["public", "group:three"])
    r_after, b_after = await send("k-first-public", ["public", "group:two"])
    assert r_after.hit is None and not r_after.conflict
    assert b_after["audience_preview"] is not None
    assert b_after["audience_grants"] == ["group:three", "public"]
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:three", "public"]

    # Reusing the preview key with different arguments still reports a conflict.
    r_conflict, _ = await send("k-first-public", ["public", "group:four"])
    assert r_conflict.conflict

    # 2. Retained-public write: `public` is already stored, so no preview is returned, the
    # write is applied and stored under the key, and retrying after a later edit replays
    # instead of overwriting `group:three` back to `group:two`.
    audiences.store(TRUNK, ["public", "group:one"])
    r3, b3 = await send("k-retained", ["public", "group:two"])
    assert r3.hit is None and b3["audience_preview"] is None
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:two", "public"]
    assert len(stored) == 2

    r4, b4 = await send("k-next-edit", ["public", "group:three"])
    assert r4.hit is None and b4["audience_preview"] is None
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:three", "public"]

    r5, b5 = await send("k-retained", ["public", "group:two"])
    assert r5.hit is not None and b5 == b3
    assert audiences.rows[TRUNK]["audience_grants"] == ["group:three", "public"]
