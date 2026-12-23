"""`code.repo.set_access` and branch inheritance: a call on a trunk gives every branch that
takes its readers the same access and leaves the others alone, in an order that leaves a
branch narrower than its trunk when it stops part-way; a branch change that sets it apart
stops it taking them; and turning them on again is refused where the gate would not read
the branch through its trunk, and confirmed through a preview on a restricted repository."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import authz
from server.code.api.models_repos import CodeRepoSetAccessInput
from server.code.app import repo_admin as h
from server.code.app import repos as repos_app
from server.code.app.audit_names import listed_namespaces
from server.code.app.index import maintainers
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
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app import direct_roles
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc

ORG = "acme"
TRUNK, B1, B3 = "code-app", "code-app-1-0", "code-app-1-3"
# The snapshot's own readers, which the world stands in for.
BRANCH_ACCESS, RESET = nc.branch_access, nc.reset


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
    """A repository whose trunk and two branches start with one classification: B3 takes
    the trunk's readers and B1 is set not to. `classes` and `policies` are each namespace's
    access; `grants` its live grants; `events` the registry writes, reads and maintainer
    syncs in order; `hidden` the branches `code.repos` hides from the caller; `on_read`
    what another call changes once a namespace's directory row has been read;
    `own_reads` how many times a caller's own admin grant was read."""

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
    fail_on: str = ""
    org_admin: bool = True
    own_admin: bool = True
    own_reads: int = 0

    def classify(self, classification: str) -> None:
        self.classes = dict.fromkeys(self.classes, classification)

    def cfg(self, ns: str) -> Any:
        branch = {TRUNK: "main", B1: "1.0", B3: "1.3"}[ns]
        held = self.fields[ns]
        return _cfg(
            ns,
            branch,
            classification=self.classes[ns],
            inherits=held == 1 if held != 2 else None,
        )

    def access(self, cfg: Any) -> BranchAccess:
        return BranchAccess(
            field=cfg.inherits_trunk_access,
            classification=self.classes[cfg.namespace],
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
            "classification": w.classes[cfg.namespace],
            "join_policy": w.policies[cfg.namespace],
            "inherits_trunk_access": w.fields[cfg.namespace],
        }

    async def directory_row(_ch: Any, _org: str, ns: str) -> dict[str, Any]:
        row = {"classification": w.classes[ns], "join_policy": w.policies[ns], "kind": "code"}
        if ns in w.on_read:
            w.on_read.pop(ns)()
        return row

    async def refresh(*_a: Any, **_k: Any) -> list[Any]:
        w.events.append("refresh")
        return []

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
        taking = tuple(ns for ns in (B1, B3) if inheritance.inherits(w.access(w.cfg(ns)), given))
        return taking, tuple(ns for ns in (B1, B3) if ns not in taking)

    async def namespace_grants(_org: str, ns: str, *, limit: int | None = None) -> Any:
        return list(w.grants.get(ns, []))

    async def holds_own_admin(*_a: Any) -> bool:
        w.own_reads += 1
        return w.own_admin

    async def listing_gates(_auth: Any, _org: str, names: Any) -> dict[str, bool | None]:
        return {ns: None if ns in w.hidden else True for ns in names}

    monkeypatch.setattr(h, "account_change", claimed)
    monkeypatch.setattr(h, "admins_change", claimed)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(h, "current_auth", lambda: None)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(h, "_directory_row", directory_row)
    monkeypatch.setattr(h, "_write_directory_access", none)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "live_row", live_row)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: w.cfg(ns))
    monkeypatch.setattr(
        identity_directory, "branch_trunk", lambda org, ns: None if ns == TRUNK else w.cfg(TRUNK)
    )
    monkeypatch.setattr(identity_directory, "trunk_branches", trunk_branches)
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
    # No repository names an audience until a test stores one (`audiences`).
    monkeypatch.setattr(code_repo_audience, "read_one", none)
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
    """Fails when each namespace's write reads the whole registry again, or a sync runs
    before the snapshot holds every write."""
    await _call(TRUNK, join_policy="closed")
    assert world.events == [
        "refresh",
        ("write", B3),
        ("write", TRUNK),
        "refresh",
        ("sync", B3),
        ("sync", TRUNK),
    ]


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


# ── audience grants ───────────────────────────────────────────────────────


@dataclass
class Audiences:
    """The stored audience grants by namespace, each write with the row it replaced (also
    in the world's `events`), and the counts a dry run reads."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    writes: list[tuple[dict[str, Any], dict[str, Any] | None]] = field(default_factory=list)
    counted: list[str] = field(default_factory=list)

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
async def test_only_an_org_admin_with_a_direct_grant_names_a_group_on_a_restricted_repository(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a group is added to a restricted repository by anyone but an org admin
    with an admin grant of their own on it, or when that grant is read for a call it
    cannot decide: a caller who is no org admin, or a removal."""
    world.classify("restricted")
    _signed_in(monkeypatch)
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
async def test_public_is_added_by_an_org_admin_through_a_confirmed_dry_run(
    world: World, audiences: Audiences, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `public` is stored without the hash of a dry run taken again, by
    anyone but an org admin, or when a stale hash is taken."""
    _signed_in(monkeypatch)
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
