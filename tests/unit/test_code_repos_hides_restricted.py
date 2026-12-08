"""code.repos: an entry the gate refused is
listed to a same-org caller as a request-only row (readable=False) whenever
its join rule lets that caller ask — open or approval — including a
restricted repository whose rule is approval; a restricted one with any other
rule is hidden from a caller with no grant or request there, as the join
answers such a caller. Nobody who may not read an entry whose rule is unread sees
it, its members and requesters included; on a rule that was read, its members and
requesters keep their row whatever the rule, and anyone else sees no closed entry
(flat ADMIN still sees a standard closed entry flagged unreadable, the adopt path).
A caller from another org sees nothing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import index_status
from server.code.app import repos as repos_mod
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config

ORG = "clickhouse"


def _cfg(ns: str, classification: str = "standard"):
    return repo_config(
        org=ORG,
        namespace=ns,
        repo="ClickHouse/x",
        git_branch="master",
        classification=classification,
        org_readable=False,
    )


@pytest.fixture
def plane(monkeypatch):
    import server.code.domain.index.repos as repos

    entries = [_cfg("code-clickhouse"), _cfg("code-example-private", "restricted")]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _status(cfg):
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()  # Statuses are cached per (org, ns)

    async def _deny_all(auth, role, org=None, namespace=None, **_kw):
        raise PermissionError("cannot access")

    monkeypatch.setattr(authz, "check_authorized", _deny_all)
    policies = {
        ("clickhouse", "code-clickhouse"): "open",
        ("clickhouse", "code-example-private"): "approval",
    }

    async def _state(auth):
        return repos_mod._DirectoryState(policies, dict.fromkeys(policies, "code"), {}, {}, set())

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    nc.reset()
    yield entries, policies
    nc.reset()
    set_current_auth(None)


def _repos(out):
    return [(r.namespace, r.readable, r.join_policy) for r in out.repos]


@pytest.mark.asyncio
async def test_same_org_viewer_sees_both_as_request_only(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert _repos(out) == [
        ("code-clickhouse", False, "open"),
        ("code-example-private", False, "approval"),
    ]
    assert all(r.counts == {} and r.git_head == "" for r in out.repos), "request-only: no contents"
    # the class rides every row, so the Code view's pill never infers "open"
    # from the viewer's own standing
    assert [r.classification for r in out.repos] == ["standard", "restricted"]


@pytest.mark.asyncio
async def test_closed_restricted_entry_is_hidden_even_from_admin(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    policies[("clickhouse", "code-example-private")] = "closed"
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert _repos(out) == [("code-clickhouse", False, "open")]


@pytest.mark.asyncio
async def test_closed_standard_entry_is_hidden_from_a_viewer_but_flagged_for_admin(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    policies[("clickhouse", "code-clickhouse")] = "closed"
    policies[("clickhouse", "code-example-private")] = "closed"
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    assert (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos == []
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert _repos(out) == [("code-clickhouse", False, "closed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("standing", ["none", "member"])
async def test_a_restricted_entry_whose_row_is_not_a_repository_s_is_listed_to_its_members_only(
    plane, monkeypatch, standing
) -> None:
    """The join and namespace.browse decide a restricted namespace from its directory
    row's kind, so an operator entry naming a namespace whose row is not (yet) code takes
    no stranger's request there and is not listed request-only to one; its members keep
    their row whatever the rule."""
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    key = ("clickhouse", "code-example-private")

    async def _state(auth):
        kinds = dict.fromkeys(policies, "code") | {key: "memory"}
        mine = {key: standing} if standing != "none" else {}
        roles = {key: "viewer"} if mine else {}
        return repos_mod._DirectoryState(policies, kinds, mine, roles, set())

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    listed = [("code-clickhouse", False, "open")]
    if standing == "member":
        listed.append(("code-example-private", False, "approval"))
    assert _repos(out) == listed


@pytest.mark.asyncio
async def test_another_org_sees_nothing(plane, monkeypatch) -> None:
    """Even where a subject of the same spelling holds a grant there: a subject names a
    person only within its org."""
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    keys = [("clickhouse", "code-clickhouse"), ("clickhouse", "code-example-private")]

    async def _state(auth):
        kinds = dict.fromkeys(keys, "code")
        return repos_mod._DirectoryState(
            policies, kinds, dict.fromkeys(keys, "member"), dict.fromkeys(keys, "viewer"), set()
        )

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    set_current_auth(
        AuthInfo(
            subject="v@acme",
            org="acme",
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    assert (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos == []


@pytest.mark.asyncio
async def test_a_refused_entry_computes_no_status(plane, monkeypatch) -> None:
    """The gate runs before the status warm-up: request-only and hidden entries
    never cost the git calls, counts reads and snapshot writes of a status."""
    from server.code.api.models_repos import CodeReposInput

    computed: list[str] = []

    async def _status(cfg):
        computed.append(cfg.namespace)
        raise AssertionError("a refused entry's status was computed")

    monkeypatch.setattr(index_status, "_repo_status", _status)
    for org in (ORG, "acme"):  # request-only rows, then another org (all hidden)
        set_current_auth(
            AuthInfo(
                subject="v@x",
                org=org,
                namespaces=("personal",),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert computed == []


@pytest.mark.asyncio
async def test_directory_restricted_entry_with_approval_rule_is_listed_for_requests(plane) -> None:
    """The row, not the config, says restricted: same outcome as the config."""
    from server.code.api.models_repos import CodeReposInput

    entries, _policies = plane
    entries[1] = _cfg("code-example-private")
    nc._cache[ORG] = (1e12, frozenset({"code-example-private"}))
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert [r.namespace for r in out.repos] == ["code-clickhouse", "code-example-private"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("by", "roles"),
    [("entry", (Role.VIEWER,)), ("row", (Role.ADMIN,))],
    ids=["by-its-entry-to-a-viewer", "by-its-row-to-an-admin"],
)
async def test_an_open_restricted_entry_is_hidden_as_the_join_answers(plane, by, roles) -> None:
    """A restricted repository whose rule is open takes no stranger's join, so it is not
    listed to one either."""
    from server.code.api.models_repos import CodeReposInput

    entries, policies = plane
    policies[("clickhouse", "code-example-private")] = "open"
    if by == "row":
        entries[1] = _cfg("code-example-private")
        nc._cache[ORG] = (1e12, frozenset({"code-example-private"}))
    set_current_auth(
        AuthInfo(subject="v@x", org=ORG, namespaces=("*",), roles=roles, is_service_account=False)
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert _repos(out) == [("code-clickhouse", False, "open")]


@pytest.mark.asyncio
@pytest.mark.parametrize("standing", ["member", "pending"])
@pytest.mark.parametrize("rule", ["open", "closed"])
@pytest.mark.parametrize(
    "ns", ["code-clickhouse", "code-example-private"], ids=["standard", "restricted"]
)
async def test_a_refused_entry_stays_listed_to_its_members_and_requesters(
    plane, monkeypatch, standing, rule, ns
) -> None:
    """A member or requester the listing's grants read finds there keeps their own row on
    the page whatever the rule (the join hides a restricted namespace only from a caller
    with no grant or request there): a member whose token does not name a restricted
    repository is told so there."""
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    policies[("clickhouse", ns)] = rule
    key = ("clickhouse", ns)
    # As the grants read gives it: a member's active row carries a role, a request none.
    roles = {key: "viewer"} if standing == "member" else {}

    async def _state(auth):
        return repos_mod._DirectoryState(
            policies, dict.fromkeys(policies, "code"), {key: standing}, roles, set()
        )

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("*",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert (ns, False, rule) in _repos(out)
    (mine,) = [r for r in out.repos if r.namespace == ns]
    restricted = ns == "code-example-private"
    reason = "not_member" if standing == "pending" else "token_scope" if restricted else "closed"
    assert (mine.my_status, mine.unreadable_reason) == (standing, reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["open", "approval"])
async def test_a_row_restricted_since_the_classification_snapshot_decides_as_the_join_does(
    plane, monkeypatch, rule: str
) -> None:
    """A directory row the listing reads as restricted decides, though the process's
    classification snapshot, refreshed every 30 s, still says standard (another replica's
    pass may have narrowed the row since): its `open` rule lists it to no stranger, as the
    join refuses one there, and its `approval` rule lists it request-only, labelled
    restricted, as the join takes a stranger's request there. A requester sees its row
    labelled restricted on either rule."""
    from server.code.api.models_repos import CodeReposInput

    _entries, policies = plane
    key = ("clickhouse", "code-clickhouse")
    policies[key] = rule
    assert not nc.is_restricted_cached(*key)
    standing: dict[tuple[str, str], str] = {}

    async def _state(auth):
        return repos_mod._DirectoryState(
            policies, dict.fromkeys(policies, "code"), standing, {}, set(), frozenset({key})
        )

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    listed = [(r.readable, r.classification) for r in out.repos if r.namespace == key[1]]
    assert listed == ([] if rule == "open" else [(False, "restricted")])
    standing[key] = "pending"
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    (mine,) = [r for r in out.repos if r.namespace == "code-clickhouse"]
    assert (mine.classification, mine.my_status) == ("restricted", "pending")


@pytest.mark.asyncio
@pytest.mark.parametrize("standing", ["none", "member", "pending"])
async def test_an_entry_whose_rule_is_unread_is_hidden(
    plane, monkeypatch: pytest.MonkeyPatch, standing: str
) -> None:
    """An unread rule lists the entry to nobody who may not read it, its members and
    requesters included: with no directory row the join takes nothing there, and after a
    failed read the rule is unknown. That holds for one restricted only by a row this
    process has not loaded."""
    from server.code.api.models_repos import CodeReposInput

    entries, policies = plane
    entries[1] = _cfg("code-example-private")
    policies.clear()
    keys = [(ORG, e.namespace) for e in entries]
    mine = {} if standing == "none" else dict.fromkeys(keys, standing)
    # As the grants read gives it: a member's active row carries a role, a request none.
    roles = dict.fromkeys(keys, "viewer") if standing == "member" else {}

    async def _state(auth):
        return repos_mod._DirectoryState({}, {}, mine, roles, set())

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("*",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    assert (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["open", "approval", "closed"])
async def test_a_restricted_repository_is_listed_exactly_where_the_join_takes_a_stranger(
    plane, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    """Its config restricted and its directory row standard: the listing offers the
    repository to a same-org stranger exactly where `namespace.join` takes their request
    (a rule of approval), and hides it where the join answers as for an absent name."""
    from server.code.api.models_repos import CodeReposInput
    from server.core.errors import NotFoundError
    from server.identity.api.models import NamespaceJoinInput
    from server.identity.app.namespace_membership import handle_namespace_join
    from tests.unit.test_join_policy import _row, _wire

    _entries, policies = plane
    policies[(ORG, "code-example-private")] = policy
    set_current_auth(
        AuthInfo(
            subject="v@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    listed = "code-example-private" in [r.namespace for r in out.repos]

    ch = _wire(monkeypatch, _row(kind="code", join_policy=policy, classification="standard"))
    ch.admins = ["ann"]
    try:
        await handle_namespace_join(
            NamespaceJoinInput(org=ORG, namespace="code-example-private", role="viewer")
        )
        taken = True
    except NotFoundError:
        taken = False
    assert listed == taken == (policy == "approval")


def test_code_repos_is_authorized_at_org_level_not_on_the_default_code_namespace() -> None:
    """A principal who has not joined master must still be able to list what
    it may join: the transport gate on the default code namespace must not
    refuse the whole page."""
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "code.repos")
    assert op.skip_namespace_authz is True
