"""One org-level call answers "what can I approve"."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.identity.app.grants as grants_mod
from server.auth.authz import CachedGate as _REAL_GATE
from server.auth.jwt import AuthInfo
from server.identity.api.models_grants import GrantsPendingForMeInput
from server.identity.domain.grants import PendingGrant
from server.identity.store import grants as grants_repo
from server.operations.base import Role, grant_rank

ORG = "clickhouse"


def _request(
    namespace: str, subject: str, at: datetime, *, has_admin: bool = False
) -> PendingGrant:
    return PendingGrant.from_row(
        {
            "namespace": namespace,
            "kind": "memory",
            "subject": subject,
            "role": "writer",
            "status": "pending",
            "pending_role": None,
            "pending_since": at,
            "granted_at": at,
            "has_admin": has_admin,
        }
    )


# The caller's own admin queue: one request on `team`.
_TEAM = _request("team", "carol", datetime(2026, 9, 18, 11), has_admin=True)


class _Store:
    """`pending_to_decide` over `rows` as the statement answers it: the requests in the
    caller's own namespaces and the others `claim` reaches (None: all of them), within the
    namespaces `within` names (None: all), newest first, a window at a time. Records each
    call."""

    def __init__(self, rows: list[PendingGrant]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    @staticmethod
    def _key(r: PendingGrant) -> tuple[int, str, str]:
        at = r.pending_since or r.granted_at
        assert at is not None
        return (int(at.timestamp()), r.namespace, r.subject)

    async def __call__(
        self,
        org: str,
        subjects: list[str],
        *,
        claim: list[str] | None,
        within: list[str] | None = None,
        after: tuple[int, str, str] | None = None,
        limit: int = 500,
        ch: Any = None,
    ) -> tuple[list[PendingGrant], tuple[int, str, str] | None]:
        self.calls.append({"subjects": subjects, "claim": claim, "within": within, "after": after})
        listed = sorted(
            (
                r
                for r in self.rows
                if (r.has_admin or claim is None or r.namespace in claim)
                and (within is None or r.namespace in within)
            ),
            key=self._key,
            reverse=True,
        )
        if after is not None:
            listed = [r for r in listed if self._key(r) < after]
        window = listed[:limit]
        return window, (self._key(window[-1]) if len(window) == limit else None)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    auth: AuthInfo,
    rows: list[PendingGrant],
    *,
    admitted: set[str],
) -> tuple[_Store, list[tuple[str, str, Role]]]:
    """The store answers from `rows`; the gate admits the caller as admin on `admitted`.
    Returns the store and the gate checks made."""
    import server.auth.aliases as aliases
    import server.auth.authz as authz

    checked: list[tuple[str, str, Role]] = []
    store = _Store(rows)

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject, subject + "@x"]

    class _Gate:
        def __init__(self, auth: AuthInfo, org: str) -> None:
            self.org = org

        async def admits(
            self, namespace: str, role: Role, *, administers_access: bool = False
        ) -> bool:
            # The check grants.approve makes, which administers access.
            assert administers_access
            checked.append((self.org, namespace, role))
            return namespace in admitted

    monkeypatch.setattr(grants_repo, "pending_to_decide", store)
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(authz, "CachedGate", _Gate)
    monkeypatch.setattr(grants_mod, "current_auth", lambda: auth)
    return store, checked


def _token(**kw: Any) -> AuthInfo:
    return AuthInfo(
        **{
            "subject": "boss",
            "org": ORG,
            "namespaces": ("*",),
            "roles": (Role.ORG_ADMIN,),
            "is_service_account": False,
            **kw,
        }
    )


def _real_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate itself decides, with no grant held (the grant map is empty in unit
    tests), no inheriting creator and no org-readable code namespace."""
    import server.auth.authz as authz
    import server.auth.service_accounts as service_accounts

    async def _none(*_: Any) -> None:
        return None

    async def _not_code(*_: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "CachedGate", _REAL_GATE)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _none)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _not_code)


@pytest.mark.asyncio
async def test_pending_for_me_reads_one_statement_scoped_by_the_callers_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    join = PendingGrant.from_row(
        {
            "namespace": "code-private",
            "kind": "code",
            "subject": "bob",
            "role": "viewer",
            "status": "pending",
            "pending_role": None,
            "pending_since": datetime(2026, 9, 18, 12),
            "granted_at": datetime(2026, 9, 18, 12),
            "has_admin": True,
        }
    )
    elevation = PendingGrant.from_row(
        {
            "namespace": "team",
            "kind": "memory",
            "subject": "carol",
            "role": "viewer",
            "status": "active",
            "pending_role": "writer",
            "pending_since": None,
            "granted_at": datetime(2026, 9, 18, 11),
            "has_admin": True,
        }
    )
    store, checked = _wire(
        monkeypatch,
        _token(subject="alice", roles=(Role.ADMIN,)),
        [join, elevation],
        admitted={"code-private", "team"},
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert store.calls == [
        {"subjects": ["alice", "alice@x"], "claim": None, "within": None, "after": None}
    ]
    # Each namespace the caller administers is asked at the role grants.approve needs.
    assert sorted(checked) == [(ORG, "code-private", Role.ADMIN), (ORG, "team", Role.ADMIN)]
    rows = {r.namespace: r for r in out.rows}
    # a join request: role IS the request
    assert (
        rows["code-private"].requested_role == "viewer"
        and rows["code-private"].current_role == "viewer"
    )
    assert rows["code-private"].kind == "code"
    # an elevation request on an existing grant
    assert rows["team"].requested_role == "writer" and rows["team"].current_role == "viewer"
    # no pending_since → falls back to granted_at so the bell can sort
    assert rows["team"].pending_since == datetime(2026, 9, 18, 11)


@pytest.mark.asyncio
async def test_an_org_admin_is_shown_the_requests_on_a_namespace_with_no_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request on a namespace no one administers waits on the org's admins: each one the
    gate admits as an admin of that namespace, where `grants.approve` will take their
    decision. A namespace the gate refuses them is not listed, and their own namespaces'
    requests take the same check. The gate is not asked past `limit` rows kept."""
    _, checked = _wire(
        monkeypatch,
        _token(),
        [
            _TEAM,
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
            _request("hidden", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "eve", datetime(2026, 9, 18, 10)),
            _request("later", "ivy", datetime(2026, 9, 18, 9)),
        ],
        admitted={"orphan", "team"},
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject, r.has_admin) for r in out.rows] == [
        ("orphan", "bob", False),
        ("team", "carol", True),
        ("orphan", "eve", False),
    ]
    # One gate check per namespace, at the role grants.approve needs.
    assert sorted(checked) == [
        (ORG, "hidden", Role.ADMIN),
        (ORG, "later", Role.ADMIN),
        (ORG, "orphan", Role.ADMIN),
        (ORG, "team", Role.ADMIN),
    ]

    checked.clear()
    limited = await grants_mod.handle_grants_pending_for_me(
        GrantsPendingForMeInput(org=ORG, limit=2)
    )
    assert [r.subject for r in limited.rows] == ["bob", "carol"]
    assert sorted(checked) == [
        (ORG, "hidden", Role.ADMIN),
        (ORG, "orphan", Role.ADMIN),
        (ORG, "team", Role.ADMIN),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roles", "listed"),
    [
        ((Role.ORG_ADMIN,), ["secret", "orphan", "team"]),
        ((Role.ADMIN,), ["orphan", "team"]),
    ],
)
async def test_the_gate_lists_a_restricted_namespace_with_no_admin_to_an_org_admin_alone(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[Role, ...], listed: list[str]
) -> None:
    """The statement reads a restricted namespace with no admin too, and the real gate
    decides it: it admits an org admin's own token as the namespace's admin, as
    grants.approve admits it there (`authz._administers_access`), and keeps the request
    off a flat admin's list, since no claim reaches a restricted namespace and to that
    caller the row would confirm the name."""
    import server.identity.app.namespace_classification as nc

    _wire(
        monkeypatch,
        _token(roles=roles),
        [
            _TEAM,
            _request("secret", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
        ],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({"secret"}))
    try:
        out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    finally:
        nc.reset()
    assert [r.namespace for r in out.rows] == listed


@pytest.mark.asyncio
async def test_a_flat_admin_is_shown_the_requests_on_a_namespace_with_no_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flat `admin` token whose claim covers a namespace with no admin passes the gate
    `grants.approve` checks there, so the request waits on it too and is listed to it."""
    import server.identity.app.namespace_classification as nc

    _wire(
        monkeypatch,
        _token(roles=(Role.ADMIN,)),
        [_TEAM, _request("orphan", "bob", datetime(2026, 9, 18, 12))],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset())
    try:
        out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    finally:
        nc.reset()
    assert [(r.namespace, r.has_admin) for r in out.rows] == [("orphan", False), ("team", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("creator_ranks", "listed"),
    [
        ({}, []),
        ({"other": 2}, []),
        ({"other": 3}, []),
        ({"orphan": 3}, [("orphan", False)]),
    ],
    ids=str,
)
async def test_a_delegated_flat_admin_is_shown_a_request_only_where_its_creator_is_admin(
    monkeypatch: pytest.MonkeyPatch,
    creator_ranks: dict[str, int],
    listed: list[tuple[str, bool]],
) -> None:
    """A delegated `*` token keeps its flat `admin` claim whatever its creator holds now,
    and the real gate admits it at admin only where its creator holds admin on that
    namespace (`authz._check_delegated`). So the request is not listed to it when its
    creator holds no grant, a writer grant or an admin grant elsewhere in the org.
    The last case is a probe of the gate, not a state the poll meets at rest. The statement
    answers `has_admin: false` for a namespace where the creator's cached map holds admin
    only while a grant change is in flight, one read landing before the change and the
    other after it. There the gate admits the token, so the refusals above come from the
    cap and not from another check."""
    from unittest.mock import AsyncMock

    import server.identity.app.namespace_classification as nc
    from server.auth import delegation
    from server.core import grant_cache

    _wire(
        monkeypatch,
        _token(
            subject="sa:bot",
            roles=(Role.ADMIN,),
            is_service_account=True,
            creator="human:carol",
            issued_at=1,
        ),
        [_request("orphan", "bob", datetime(2026, 9, 18, 12))],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))

    async def _maps(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(dict(creator_ranks) if subject == "human:carol" else {})

    monkeypatch.setattr(grant_cache, "grant_map", _maps)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset())
    try:
        out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    finally:
        nc.reset()
    assert [(r.namespace, r.has_admin) for r in out.rows] == listed


@pytest.mark.asyncio
async def test_a_platform_admin_is_shown_the_requests_but_not_a_repositorys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform admin passes `org_admin` in any org, and the real gate admits them as an
    admin of any namespace of it but a repository, which their authority does not
    administer: a repository's request stays off their list."""
    from server.auth.directory import directory

    async def _is_repository(org: str, namespace: str, **_: bool) -> bool:
        return namespace == "repo"

    _wire(
        monkeypatch,
        _token(subject="ops", org="home", roles=(Role.PLATFORM_ADMIN,)),
        [
            _TEAM,
            _request("repo", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
        ],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    monkeypatch.setattr(directory(), "is_repository", _is_repository)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject, r.has_admin) for r in out.rows] == [
        ("orphan", "bob", False),
        ("team", "carol", True),
    ]


@pytest.mark.asyncio
async def test_a_platform_admin_whose_own_claim_covers_a_repository_is_shown_its_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In their own org, a platform admin's `*` claim admits them as the repository's
    admin, as `grants.approve` does, without their platform authority."""
    from server.auth.directory import directory

    async def _is_repository(org: str, namespace: str, **_: bool) -> bool:
        return namespace == "repo"

    _wire(
        monkeypatch,
        _token(subject="ops", roles=(Role.PLATFORM_ADMIN,)),
        [_TEAM, _request("repo", "dan", datetime(2026, 9, 18, 13))],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    monkeypatch.setattr(directory(), "is_repository", _is_repository)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.has_admin) for r in out.rows] == [("repo", False), ("team", True)]


# A request in each of two namespaces the token's subject administers.
_IN_A = _request("ns-a", "carol", datetime(2026, 9, 18, 12), has_admin=True)
_IN_B = _request("ns-b", "dan", datetime(2026, 9, 18, 11), has_admin=True)


def _held(
    monkeypatch: pytest.MonkeyPatch,
    ranks: dict[str, dict[str, str]],
    *,
    restricted: frozenset[str] = frozenset(),
) -> None:
    """Each subject's live grants, by namespace, as the grant cache reads them, and the
    namespaces the directory restricts."""
    import server.identity.app.namespace_classification as nc
    from server.core import grant_cache

    async def _read(org: str, subject: str) -> grant_cache.GrantMap:
        held = ranks.get(subject, {})
        return grant_cache.GrantMap(ranks={ns: grant_rank(r) for ns, r in held.items()})

    monkeypatch.setattr(grant_cache, "_read", _read)
    monkeypatch.setitem(nc._cache, ORG, (1e12, restricted))


@pytest.mark.asyncio
async def test_a_delegated_token_is_shown_no_request_where_its_creator_is_not_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service account's token made from its creator's holds no more than the creator
    does now: `grants.approve` refuses it where the creator holds no admin grant, though
    the account itself does, so that namespace's request is not listed to it."""
    from server.auth import delegation

    async def _active(org: str, creator: str) -> bool:
        return True

    monkeypatch.setattr(delegation, "creator_account_active", _active)
    _wire(
        monkeypatch,
        _token(
            subject="sa:bot",
            roles=(Role.ADMIN,),
            creator="alice",
            is_service_account=True,
        ),
        [_IN_A, _IN_B],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(monkeypatch, {"sa:bot": {"ns-a": "admin", "ns-b": "admin"}, "alice": {"ns-a": "admin"}})
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject) for r in out.rows] == [("ns-a", "carol")]


@pytest.mark.asyncio
async def test_a_role_map_token_is_shown_only_the_requests_its_map_names_at_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token whose claim names `ns-a: admin` alone decides nowhere else, whatever its
    subject administers: the subject's other namespace's request is not listed to it."""
    store, _ = _wire(
        monkeypatch,
        _token(roles=(Role.ADMIN,), namespaces=("ns-a",), ns_roles=(("ns-a", "admin"),)),
        [_IN_A, _IN_B],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(monkeypatch, {"boss": {"ns-a": "admin", "ns-b": "admin"}})
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject) for r in out.rows] == [("ns-a", "carol")]
    # The statement reads the namespaces the map names at admin alone.
    assert [c["within"] for c in store.calls] == [["ns-a"]]


@pytest.mark.asyncio
async def test_a_sign_in_admin_is_shown_the_requests_of_every_namespace_they_administer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in's claim names the person's own namespace and their grants decide
    elsewhere, so the gate admits them as admin wherever they hold an admin grant."""
    _wire(
        monkeypatch,
        _token(roles=(Role.WRITER,), namespaces=("personal",)),
        [_IN_A, _IN_B],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(monkeypatch, {"boss": {"ns-a": "admin", "ns-b": "admin"}})
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject) for r in out.rows] == [("ns-a", "carol"), ("ns-b", "dan")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roles", "listed"),
    [
        # A person who is no org admin signs in as `writer`: the restricted gate reads the
        # token's own role, below admin, so `grants.approve` refuses them on `ns-b`.
        ((Role.WRITER,), ["ns-a"]),
        # An org admin's sign-in carries `org_admin`, which reaches admin there.
        ((Role.ORG_ADMIN,), ["ns-a", "ns-b"]),
    ],
)
async def test_a_restricted_namespace_is_listed_only_to_a_token_whose_own_role_is_admin(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[Role, ...], listed: list[str]
) -> None:
    """On a restricted namespace the gate also needs the token's own role at admin, beside
    the person's direct admin grant and the name in the claim (a sign-in names each
    restricted namespace its person holds a grant on). A sign-in whose own role is below
    admin cannot approve the request there, so it is not listed to it."""
    _wire(
        monkeypatch,
        _token(roles=roles, namespaces=("personal", "ns-b")),
        [_IN_A, _IN_B],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(
        monkeypatch,
        {"boss": {"ns-a": "admin", "ns-b": "admin"}},
        restricted=frozenset({"ns-b"}),
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [r.namespace for r in out.rows] == listed


@pytest.mark.asyncio
async def test_a_restricted_request_is_not_listed_to_a_token_acting_for_its_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a token acting for a person (one with a creator), here a group consent's
    token carrying the bot's `admin`, is shown a request on a restricted namespace the
    person administers: the gate counts its own role there as `writer` at most, so
    `grants.approve` refuses it. A token an operator mints in the person's name with the
    same map decides it, and is shown it."""
    from server.auth import delegation
    from server.auth.jwt import mint_token, verify_token
    from tests.unit.delegation_tokens import CONSENT, delegation_token

    async def _active(org: str, creator: str) -> bool:
        return True

    roles = {"ns-a": "admin", "ns-b": "admin"}
    group = verify_token(
        delegation_token(
            "boss", ORG, ns_roles=roles, parents=[CONSENT, "f" * 32], delegation_group="eng"
        )
    )
    operator = verify_token(mint_token("boss", ORG, list(roles), [], ns_roles=roles, jti="op-1"))
    assert group.creator == "boss" and not operator.creator
    monkeypatch.setattr(delegation, "creator_account_active", _active)
    for token, listed in ((group, ["ns-a"]), (operator, ["ns-a", "ns-b"])):
        _wire(monkeypatch, token, [_IN_A, _IN_B], admitted=set())
        _real_gate(monkeypatch)
        _held(
            monkeypatch,
            {"boss": {"ns-a": "admin", "ns-b": "admin"}},
            restricted=frozenset({"ns-b"}),
        )
        out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
        assert [r.namespace for r in out.rows] == listed, token.creator


@pytest.mark.asyncio
async def test_a_refusal_the_gate_could_not_verify_marks_the_poll_the_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The directory unreadable for a namespace with no admin: the gate refuses its
    request, and the poll counts as the server's failure (`fail_closed`), not a clean
    answer."""
    from server.auth import fail_closed
    from server.auth.directory import ClassificationUnavailable, directory
    from server.core import request_work

    async def _is_restricted(org: str, namespace: str) -> bool:
        if namespace == "unread":
            raise ClassificationUnavailable("no snapshot")
        return False

    _wire(
        monkeypatch,
        _token(),
        [
            _TEAM,
            _request("unread", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
        ],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    monkeypatch.setattr(directory(), "is_restricted", _is_restricted)
    request_work.begin()
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [r.namespace for r in out.rows] == ["orphan", "team"]
    assert fail_closed.answered_unverified()


@pytest.mark.asyncio
async def test_an_unverified_refusal_in_a_namespace_the_subject_administers_marks_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The subject's admin grant does not stand in for the gate: with the directory
    unreadable for `ns-b`, which the person administers, the gate refuses its request,
    the request is not listed, and the poll counts as the server's failure, not a clean
    answer."""
    from server.auth import fail_closed
    from server.auth.directory import ClassificationUnavailable, directory
    from server.core import request_work

    async def _is_restricted(org: str, namespace: str) -> bool:
        if namespace == "ns-b":
            raise ClassificationUnavailable("no snapshot")
        return False

    _wire(
        monkeypatch,
        _token(roles=(Role.WRITER,), namespaces=("personal",)),
        [_IN_A, _IN_B],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(monkeypatch, {"boss": {"ns-a": "admin", "ns-b": "admin"}})
    monkeypatch.setattr(directory(), "is_restricted", _is_restricted)
    request_work.begin()
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [r.namespace for r in out.rows] == ["ns-a"]
    assert fail_closed.answered_unverified()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roles", "labelled", "listed"),
    [
        # Controls: with no default label, each caller is shown what it decides.
        ((Role.WRITER,), False, ["ns-a", "ns-b"]),
        ((Role.ORG_ADMIN,), False, ["ns-a", "ns-b", "lab"]),
        # `hr`, which the label names, is read by the org admin alone.
        ((Role.WRITER,), True, ["ns-a"]),
        ((Role.ORG_ADMIN,), True, ["ns-a", "ns-b", "lab"]),
    ],
)
async def test_a_namespace_with_a_default_label_is_listed_only_to_a_holder_of_its_label(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[Role, ...], labelled: bool, listed: list[str]
) -> None:
    """The gate refuses a namespace whose default label the request does not hold
    (`namespace_labels.filter_reach`), so `grants.approve` admits no one there who does
    not hold it: its request is not listed to the sign-in of a person who administers it
    without reading `hr`, and is listed to an org admin, who reads it, one on such a
    namespace with no admin included."""
    from server.auth import namespace_labels

    hidden = [{"namespace": ns, "default_label": ["hr"]} for ns in ("ns-b", "lab")]

    async def _state(org: str) -> Any:
        return namespace_labels._state_of(hidden if labelled else [])

    _wire(
        monkeypatch,
        _token(roles=roles, namespaces=("personal",)),
        [_IN_A, _IN_B, _request("lab", "eve", datetime(2026, 9, 18, 10))],
        admitted=set(),
    )
    _real_gate(monkeypatch)
    _held(monkeypatch, {"boss": {"ns-a": "admin", "ns-b": "admin"}})
    monkeypatch.setattr(namespace_labels, "_state", _state)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [r.namespace for r in out.rows] == listed


@pytest.mark.asyncio
async def test_refused_rows_filling_the_first_window_do_not_hide_older_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate runs after the read, so a window of refused rows is followed by the next,
    each starting after the last row read, until `limit` rows pass; each namespace is
    checked once."""
    monkeypatch.setattr(grants_mod, "_WINDOW", 2)
    dan, fay, gus = (
        _request("hidden", s, datetime(2026, 9, 18, h, m))
        for s, h, m in (("dan", 14, 0), ("fay", 13, 0), ("gus", 12, 30))
    )
    bob = _request("orphan", "bob", datetime(2026, 9, 18, 12))
    store, checked = _wire(
        monkeypatch,
        _token(),
        [dan, fay, gus, bob, _TEAM, _request("orphan", "eve", datetime(2026, 9, 18, 10))],
        admitted={"orphan", "team"},
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG, limit=2))
    assert [(r.namespace, r.subject) for r in out.rows] == [("orphan", "bob"), ("team", "carol")]
    # Three refused rows fill the first window and half the second.
    assert [c["after"] for c in store.calls] == [None, _Store._key(fay), _Store._key(bob)]
    assert sorted(checked) == [
        (ORG, "hidden", Role.ADMIN),
        (ORG, "orphan", Role.ADMIN),
        (ORG, "team", Role.ADMIN),
    ]


@pytest.mark.asyncio
async def test_a_poll_reads_at_most_four_windows_then_the_callers_own_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The windows a poll reads are capped: past them, a longer backlog of refused rows
    hides an older request on a namespace with no admin until it shrinks, but not one in
    the caller's own namespaces, which one more read takes from where the windows
    stopped. That read's rows pass the gate too."""
    monkeypatch.setattr(grants_mod, "_WINDOW", 1)
    refused = [
        _request("hidden", f"u{i}", datetime(2026, 9, 18, 14, i))
        for i in range(grants_mod._MAX_WINDOWS)
    ]
    admitted = {"orphan", "team"}
    store, _ = _wire(
        monkeypatch,
        _token(),
        [*refused, _request("orphan", "bob", datetime(2026, 9, 18, 12)), _TEAM],
        admitted=admitted,
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG, limit=1))
    assert [(r.namespace, r.subject) for r in out.rows] == [("team", "carol")]
    *windows, own = store.calls
    assert len(windows) == grants_mod._MAX_WINDOWS
    assert all(c["claim"] is None for c in windows)
    assert (own["claim"], own["after"]) == ([], _Store._key(refused[0]))

    admitted.discard("team")
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG, limit=1))
    assert out.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth", "claim"),
    [
        # An org admin's own authority reaches past its claim in its own org, except the
        # `write_namespaces` the gate holds it to (`authz.org_reach`). On a token its
        # principal does not use itself, such as a third-party client's sign-in session, it
        # reads within the names its claim gives, its writable set first, as the gate's
        # can_write does; all of them for `*`; and nothing in another org.
        (_token(namespaces=("a", "b")), None),
        (_token(namespaces=("a",), write_namespaces=("b",)), ["b"]),
        (_token(), None),
        (_token(namespaces=("a", "b"), session_id="s1"), ["a", "b"]),
        (_token(session_id="s1"), None),
        (_token(org="home", namespaces=("a",)), []),
        # A platform admin's own authority reaches past its claim, in any org, except the
        # `write_namespaces` the gate holds it to: those names in its own org, and no
        # namespace of another org.
        (_token(org="home", namespaces=("a",), roles=(Role.PLATFORM_ADMIN,)), None),
        (_token(write_namespaces=("b",), roles=(Role.PLATFORM_ADMIN,)), ["b"]),
        (_token(org="home", write_namespaces=("b",), roles=(Role.PLATFORM_ADMIN,)), []),
        # A third-party client's sign-in session does not wield platform_admin, which
        # counts as writer there: no org authority, in its own org or another. Loom's own
        # sign-in session wields it.
        (
            _token(
                namespaces=("a",),
                roles=(Role.PLATFORM_ADMIN,),
                session_id="s1",
                first_party=False,
            ),
            [],
        ),
        (
            _token(
                org="home",
                namespaces=("a",),
                roles=(Role.PLATFORM_ADMIN,),
                session_id="s1",
                first_party=False,
            ),
            [],
        ),
        (
            _token(
                org="home",
                namespaces=("a",),
                roles=(Role.PLATFORM_ADMIN,),
                session_id="s1",
                first_party=True,
            ),
            None,
        ),
        # A claim of no namespace admits nothing without that reach. A flat admin token
        # reads the names its claim gives, which the gate admits it to as their admin; a
        # writer's admits it nowhere at admin. A scoped token reads none, whatever its roles.
        (_token(namespaces=()), None),
        (_token(namespaces=(), session_id="s1"), []),
        (_token(roles=(Role.ADMIN,)), None),
        (_token(namespaces=("a",), roles=(Role.ADMIN,)), ["a"]),
        (_token(org="home", roles=(Role.ADMIN,)), []),
        (_token(roles=(Role.WRITER,)), []),
        (_token(ns_roles=(("team", "admin"),)), []),
    ],
)
async def test_the_statement_reads_what_the_claim_leaves_the_gate_to_admit(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, claim: list[str] | None
) -> None:
    """`claim` is the namespaces with no admin the statement reads: None for every one,
    [] for none."""
    store, _ = _wire(monkeypatch, auth, [_TEAM], admitted={"team"})
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [c["claim"] for c in store.calls] == [claim]
    assert [(r.namespace, r.has_admin) for r in out.rows] == [("team", True)]


@pytest.mark.parametrize("org", ["", "-", "*"])
def test_platform_authority_reaches_past_the_claim_in_a_tenant_org_only(org: str) -> None:
    """A platform admin's own authority reaches past its claim in a tenant org
    (`authz.platform_reach`), never in an org of `''`, `-` or `*`: there the bell reads no
    namespace with no admin for a token of another org."""
    from server.auth.authz import platform_reach

    auth = _token(org="home", namespaces=("a",), roles=(Role.PLATFORM_ADMIN,))
    assert platform_reach(auth, ORG) and not platform_reach(auth, org)
    assert grants_mod._claim_names(auth, ORG) is None
    assert grants_mod._claim_names(auth, org) == []


@pytest.mark.asyncio
async def test_the_statement_on_clickhouse_local() -> None:
    """The one pass on real SQL. `boss` administers `own`, so its requests (a join and an
    elevation) carry `has_admin`. A claim of None adds the requests on namespaces with no
    live admin (`orphan`'s admin grant is revoked; `secret` is restricted, which the gate
    decides), a claim of names those within it and a claim of [] none, never on a
    directory row that is inactive or missing, never boss's own request, and never on a
    namespace someone else administers; a namespace boss administers is read with no
    directory row (`bare`). `within` reads its namespaces alone. A full window's cursor
    starts the next after its last row, requests in the same second ordered by namespace,
    then subject."""
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    directory = [
        ("own", 1, "standard"),
        ("orphan", 1, "standard"),
        ("adminned", 1, "standard"),
        ("other", 1, "standard"),
        ("secret", 1, "restricted"),
        ("gone", 0, "standard"),
    ]
    admin, pending = "'active', NULL, NULL", "'pending', NULL"
    grants = [
        ("own", "boss", "admin", "08:00", "NULL", admin),
        ("own", "req", "writer", "09:00", "NULL", f"{pending}, '2026-09-18 09:00:00'"),
        ("own", "hal", "viewer", "07:00", "NULL", "'active', 'writer', '2026-09-18 10:00:00'"),
        ("orphan", "old", "admin", "06:00", "'2026-09-18 07:00:00'", admin),
        ("orphan", "bob", "writer", "12:00", "NULL", f"{pending}, '2026-09-18 12:00:00'"),
        ("orphan", "ivy", "writer", "12:00", "NULL", f"{pending}, '2026-09-18 12:00:00'"),
        ("orphan", "boss", "writer", "13:00", "NULL", f"{pending}, '2026-09-18 13:00:00'"),
        ("adminned", "ann", "admin", "08:00", "NULL", admin),
        ("adminned", "carol", "writer", "11:00", "NULL", f"{pending}, '2026-09-18 11:00:00'"),
        ("other", "fay", "writer", "11:30", "NULL", f"{pending}, '2026-09-18 11:30:00'"),
        ("other", "kim", "writer", "12:00", "NULL", f"{pending}, '2026-09-18 12:00:00'"),
        ("bare", "boss", "admin", "08:00", "NULL", admin),
        ("bare", "jo", "writer", "08:30", "NULL", f"{pending}, '2026-09-18 08:30:00'"),
        ("secret", "dan", "writer", "14:00", "NULL", f"{pending}, '2026-09-18 14:00:00'"),
        ("gone", "eve", "writer", "15:00", "NULL", f"{pending}, '2026-09-18 15:00:00'"),
        ("nodir", "gus", "writer", "16:00", "NULL", f"{pending}, '2026-09-18 16:00:00'"),
    ]
    ch = LocalCH(
        ddl("namespaces"),
        ddl("namespace_grants"),
        "INSERT INTO loom.namespaces (org, namespace, kind, active, classification, created_at,"
        " updated_at) VALUES "
        + ", ".join(
            f"('{ORG}', '{n}', 'memory', {a}, '{c}', now(), now())" for n, a, c in directory
        ),
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
        " granted_by, revoked_at, version, status, pending_role, pending_since) VALUES "
        + ", ".join(
            f"('{ORG}', '{n}', '{s}', '{r}', '2026-09-18 {t}:00', 'o', {rev}, 1, {rest})"
            for n, s, r, t, rev, rest in grants
        ),
    )

    async def read(
        claim: list[str] | None, within: list[str] | None = None
    ) -> list[tuple[str, str, bool]]:
        rows, cursor = await grants_repo.pending_to_decide(
            ORG, ["boss"], claim=claim, within=within, ch=ch
        )
        assert cursor is None
        return [(r.namespace, r.subject, r.has_admin) for r in rows]

    own = [("own", "hal", True), ("own", "req", True), ("bare", "jo", True)]
    noon = [("other", "kim", False), ("orphan", "ivy", False), ("orphan", "bob", False)]
    every = [("secret", "dan", False), *noon, ("other", "fay", False), *own]
    assert await read([]) == own
    assert await read(None) == every
    assert await read(["orphan"]) == [*noon[1:], *own]
    assert await read(None, within=["bare", "orphan"]) == [*noon[1:], ("bare", "jo", True)]
    assert await read(None, within=[]) == []

    paged: list[tuple[str, str]] = []
    after: grants_repo.PendingCursor | None = None
    for _ in range(10):
        rows, after = await grants_repo.pending_to_decide(
            ORG, ["boss"], claim=None, after=after, limit=1, ch=ch
        )
        paged += [(r.namespace, r.subject) for r in rows]
        if after is None:
            break
    assert paged == [(n, s) for n, s, _ in every]


def test_a_request_read_without_has_admin_is_an_error_not_an_administered_one() -> None:
    """A row the gate would skip for lacking the column fails instead."""
    row = {"namespace": "orphan", "subject": "bob", "role": "writer", "status": "pending"}
    with pytest.raises(KeyError):
        PendingGrant.from_row(row)


@pytest.mark.asyncio
async def test_pending_for_me_without_a_principal_is_empty(monkeypatch) -> None:
    monkeypatch.setattr(grants_mod, "current_auth", lambda: None)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert out.rows == []


def test_the_op_is_registered_org_level_and_not_listed_on_the_curated_toolsets() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import op_toolsets

    op = OPERATIONS_BY_NAME["grants.pending_for_me"]
    assert op.required_role == Role.VIEWER and op.idempotent
    # by-name only: the 14,000-token listing ceiling is untouched
    assert not ({"core", "coding", "atomic"} & set(op_toolsets("grants.pending_for_me")))
