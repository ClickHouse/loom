"""`code.repo.set_access` and branch inheritance: a call on a trunk gives every branch that
takes its readers the same access and leaves the others alone, in an order that leaves a
branch narrower than its trunk when it stops part-way; a branch change that sets it apart
stops it taking them; and turning them on again is refused where the gate would not read
the branch through its trunk, and confirmed through a preview on a restricted repository."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.code.api.models_repos import CodeRepoSetAccessInput
from server.code.app import repo_admin as h
from server.code.app.index import maintainers
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.inheritance import BranchAccess
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app import direct_roles
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc

ORG = "acme"
TRUNK, B1, B3 = "code-app", "code-app-1-0", "code-app-1-3"


def _cfg(ns: str, branch: str, *, classification: str, inherits: bool | None) -> Any:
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
        source="registry",
        inherits_trunk_access=inherits,
    )


@dataclass
class World:
    """A repository whose trunk and two branches share one classification: B3 takes the
    trunk's readers and B1 is set not to. `grants` are each namespace's live grants."""

    classification: str = "standard"
    policies: dict[str, str] = field(
        default_factory=lambda: {TRUNK: "approval", B1: "approval", B3: "approval"}
    )
    fields: dict[str, int] = field(default_factory=lambda: {TRUNK: 2, B1: 0, B3: 1})
    grants: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    writes: list[tuple[str, str, str, int | None]] = field(default_factory=list)
    fail_on: str = ""
    org_admin: bool = True
    own_admin: bool = True

    def cfg(self, ns: str) -> Any:
        branch = {TRUNK: "main", B1: "1.0", B3: "1.3"}[ns]
        held = self.fields[ns]
        return _cfg(
            ns,
            branch,
            classification=self.classification,
            inherits=held == 1 if held != 2 else None,
        )

    def access(self, cfg: Any) -> BranchAccess:
        return BranchAccess(
            field=cfg.inherits_trunk_access,
            classification=self.classification,
            join_policy=self.policies[cfg.namespace],
            configured=False,
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    @asynccontextmanager
    async def claimed(*_a: Any, **_k: Any) -> Any:
        yield

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    async def live_row(cfg: Any, ch: Any = None) -> dict[str, Any]:
        return {
            "active": True,
            "classification": w.classification,
            "join_policy": w.policies[cfg.namespace],
            "inherits_trunk_access": w.fields[cfg.namespace],
        }

    async def directory_row(_ch: Any, _org: str, ns: str) -> dict[str, Any]:
        return {"classification": w.classification, "join_policy": w.policies[ns], "kind": "code"}

    async def upsert(cfg: Any, *, classification: str, join_policy: str, **k: Any) -> None:
        if w.fail_on == cfg.namespace:
            raise BackendUnavailableError("the registry write failed")
        value = k.get("inherits_trunk_access")
        w.writes.append((cfg.namespace, classification, join_policy, value))
        w.policies[cfg.namespace] = join_policy
        if value is not None:
            w.fields[cfg.namespace] = value

    async def trunk_branches(_org: str, trunk: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        assert trunk == TRUNK
        taking = tuple(ns for ns in (B1, B3) if w.fields[ns] == 1)
        return taking, tuple(ns for ns in (B1, B3) if ns not in taking)

    async def namespace_grants(_org: str, ns: str, *, limit: int | None = None) -> Any:
        return list(w.grants.get(ns, []))

    async def holds_own_admin(*_a: Any) -> bool:
        return w.own_admin

    monkeypatch.setattr(h, "account_change", claimed)
    monkeypatch.setattr(h, "admins_change", claimed)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(h, "current_auth", lambda: None)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(h, "_directory_row", directory_row)
    monkeypatch.setattr(h, "_write_directory_access", none)
    monkeypatch.setattr(reg, "refresh_db_repos", none)
    monkeypatch.setattr(reg, "live_row", live_row)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: w.cfg(ns))
    monkeypatch.setattr(
        identity_directory, "trunk_entry", lambda org, ns: None if ns == TRUNK else w.cfg(TRUNK)
    )
    monkeypatch.setattr(identity_directory, "trunk_branches", trunk_branches)
    monkeypatch.setattr(nc, "restricted_set", none)
    monkeypatch.setattr(nc, "branch_access", w.access)
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: None)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(maintainers, "sync_quietly", none)
    monkeypatch.setattr(maintainers, "holds_own_admin", holds_own_admin)
    monkeypatch.setattr(direct_roles, "namespace_grants", namespace_grants)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.org_admin)
    monkeypatch.setattr(authz, "may_act_in_org", lambda auth, org: True)
    return w


def _signed_in(monkeypatch: pytest.MonkeyPatch, refused: Exception | None = None) -> None:
    async def restricted_refusal(*_a: Any) -> Exception | None:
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
async def test_a_restricted_branch_takes_its_trunk_readers_through_a_confirmed_preview(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run writes, when it counts a holder the branch already has, or
    when a confirm lands with a hash taken before a grant on the trunk changed."""
    world.classification = "restricted"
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
    world.classification = "restricted"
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


@pytest.mark.asyncio
async def test_a_preview_past_its_bound_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.classification = "restricted"
    world.grants = {
        TRUNK: [(f"p{i}@example.com", "viewer") for i in range(h._PREVIEW_MAX_GRANTS + 1)]
    }
    _signed_in(monkeypatch)
    detail = await _refused(B1, inherits_trunk_access=True, dry_run=True)
    assert detail["reason"] == "preview_too_large" and world.writes == []
