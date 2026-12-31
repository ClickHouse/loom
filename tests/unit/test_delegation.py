"""One delegation policy (server/auth/delegation.py): a child token gets
`requested ∩ parent ceiling ∩ the creator's live grants`, where a per-namespace
child of a primary token takes the grant alone on a standard namespace, and the
per-request gate keeps it there. The parent/child matrix over standard, restricted,
cross-namespace and cross-org targets; narrow parents with a broad creator;
revoked parents and creators; a disabled account; expiry. Hermetic: grants,
the directory and the account lookup are faked."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from fastapi import HTTPException

from server.auth import authz, context, delegation, fail_closed, revocation, sharing
from server.auth.delegation import DEFAULT_TTL_DAYS, NothingToDelegate, delegate
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo, AuthorizationClaims, TokenError, mint_token, verify_token
from server.core import grant_cache
from server.core.principals import EVERYONE, PUBLIC
from server.operations.base import Role, grant_rank
from tests.unit.delegation_tokens import CONSENT, delegation_token
from tests.unit.restricted_directory import RESTRICTED, RestrictedDirectory

ORG, OTHER = "o", "other"
# Taken before tests/unit/conftest.py stubs it out for the fakes that have no store.
_REFUSE_A_REVOKED_PARENT = delegation._refuse_a_revoked_parent
DAY = 86400


class _CH:
    """Answers the grants listing `resolve_my_namespaces` reads."""

    def __init__(self, grants: dict[tuple[str, str, str], Role]) -> None:
        self.grants = grants

    async def query_all(self, sql: str, params: Any = None, **k: Any) -> list[dict[str, Any]]:
        subs = set(params.get("subs", []))
        return [
            {"namespace": ns}
            for (org, ns, sub) in self.grants
            if org == params["org"] and sub in subs
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """alice holds writer on a, b and the restricted namespace; nothing on c."""
    grants: dict[tuple[str, str, str], Role] = {
        (ORG, "a", "alice"): Role.WRITER,
        (ORG, "b", "alice"): Role.WRITER,
        (ORG, RESTRICTED, "alice"): Role.WRITER,
        (OTHER, "x", "alice"): Role.WRITER,
    }
    state: dict[str, Any] = {"grants": grants, "active": True}

    async def grant_role_for(org: str, ns: str, subject: str) -> Role | None:
        return grants.get((org, ns, subject))

    async def account_active(org: str, creator: str) -> bool:
        return bool(state["active"])

    async def best_grant(org: str, creator: str) -> Role | None:
        held = [r for (o, _ns, sub), r in grants.items() if (o, sub) == (org, creator)]
        return max(held, default=None)

    async def aliases(org: str, subject: str, **k: Any) -> list[str]:
        return [subject]

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "directory", lambda: RestrictedDirectory())
    monkeypatch.setattr(context, "directory", lambda: RestrictedDirectory())
    monkeypatch.setattr(delegation, "creator_account_active", account_active)
    monkeypatch.setattr(delegation, "creator_best_grant", best_grant)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", aliases)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH(grants))

    async def grant_map_read(org: str, subject: str) -> grant_cache.GrantMap:
        # The maps the listings ask the gate through (`authz.CachedGate`).
        ranks = {
            ns: grant_rank(r.name.lower())
            for (o, ns, s), r in grants.items()
            if o == org and s == subject
        }
        return grant_cache.GrantMap(ranks=ranks)

    monkeypatch.setattr(grant_cache, "_read", grant_map_read)
    return state


def _login(**kw: Any) -> AuthInfo:
    """A primary flat token, as login mints it."""
    base: dict[str, Any] = {
        "subject": "alice",
        "org": ORG,
        "namespaces": ("a",),
        "roles": (Role.WRITER,),
        "is_service_account": False,
        "token_id": "login-1",
        "issued_at": int(time.time()),
    }
    return AuthInfo(**{**base, **kw})


def _scoped() -> AuthInfo:
    return _login(roles=(), ns_roles=(("a", "writer"),), is_service_account=True, token_id="sc-1")


def _delegated_list() -> AuthInfo:
    return _login(creator="alice", parents=("login-1",), token_id="dl-1")


async def _child(parent: AuthInfo, requested: dict[str, str | None], **kw: Any) -> AuthInfo:
    """Mint the child and read it back as the gate would see it."""
    d = await delegate(
        parent,
        org=kw.pop("org", ORG),
        requested=requested,
        scoped=kw.pop("scoped", False),
        ttl_seconds=kw.pop("ttl_seconds", None),
        is_service_account=kw.pop("is_service_account", True),
    )
    return verify_token(d.mint(kw.pop("subject", "sa:bot")))


@pytest.mark.asyncio
async def test_skip_refused_leaves_a_refused_name_out_and_refuses_when_none_is_left(
    world,
) -> None:
    """A name the creator holds nothing on is refused by default and left out under
    `skip_refused`; with nothing left to delegate, the refusal stands, typed so the
    caller can tell it from a refusal of the parent."""
    asked: dict[str, str | None] = {"a": "viewer", "c": "viewer", "b": "viewer"}
    with pytest.raises(HTTPException) as refused:
        await delegate(
            _login(),
            org=ORG,
            requested=asked,
            scoped=True,
            ttl_seconds=60,
            is_service_account=False,
        )
    assert "'c'" in refused.value.detail["message"]
    kept = await delegate(
        _login(),
        org=ORG,
        requested=asked,
        scoped=True,
        ttl_seconds=60,
        is_service_account=False,
        skip_refused=True,
    )
    assert kept.namespaces == ["a", "b"]
    assert kept.ns_roles == {"a": "viewer", "b": "viewer"}
    with pytest.raises(NothingToDelegate) as nothing:
        await delegate(
            _login(),
            org=ORG,
            requested={"c": "viewer"},
            scoped=True,
            ttl_seconds=60,
            is_service_account=False,
            skip_refused=True,
        )
    assert nothing.value.status_code == 403
    assert nothing.value.detail == {
        "code": "AUTH_INSUFFICIENT",
        "message": "cannot delegate access to any of the requested namespaces",
    }


@pytest.mark.asyncio
async def test_the_creator_s_grants_are_read_side_by_side_within_their_bound(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child over many namespaces reads the creator's grant on each side by side, never
    more than the bound at once, and keeps request order; a read that failed leaves the
    namespace out and stays noted for the caller, as a read in line does."""
    names = [f"n{i}" for i in range(3 * delegation._GRANT_READS_AT_ONCE)]
    running = most = 0

    async def grant_role_for(org: str, ns: str, subject: str) -> Role | None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        if ns == "n3":
            fail_closed.note_unreadable()
            return None
        return Role.WRITER

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    fail_closed.reset()
    kept = await delegate(
        _login(),
        org=ORG,
        requested=dict.fromkeys(names, "viewer"),
        scoped=True,
        ttl_seconds=60,
        is_service_account=False,
        skip_refused=True,
    )
    assert kept.namespaces == [n for n in names if n != "n3"]
    assert most == delegation._GRANT_READS_AT_ONCE
    assert fail_closed.unreadable()


@pytest.mark.asyncio
async def test_a_child_token_does_not_inherit_capture_origin(world) -> None:
    admin = _login()
    approved = await delegate(
        admin,
        org=ORG,
        requested={"a": "writer"},
        scoped=True,
        ttl_seconds=3600,
        is_service_account=True,
    )
    parent = verify_token(approved.mint("sa:capture", capture_origin="claude-code"))
    assert parent.capture_origin == "claude-code"
    child_claims = await delegate(
        parent,
        org=ORG,
        requested={"a": "writer"},
        scoped=False,
        ttl_seconds=None,
        is_service_account=True,
    )
    child = verify_token(child_claims.mint("sa:child"))
    assert child.capture_origin == ""
    assert child.roles == (Role.WRITER,)
    assert child.parents == (*parent.parents, parent.token_id)
    assert await _reaches(child, "a", Role.WRITER)


@pytest.mark.asyncio
async def test_a_child_of_a_flagged_bots_token_narrows_as_the_bot_does(world) -> None:
    """Fails when a token minted from a flagged bot's token drops the bot's flags, which
    would serve the child wider than the bot, or when an unflagged parent's child gains
    a claim."""
    from server.auth.bot_flags import BotFlags

    world["grants"][(ORG, "a", "sa:triage")] = Role.WRITER
    grants_only = BotFlags(grants_only=True, grants_only_max_role=Role.WRITER)
    for flags in (BotFlags(), grants_only):
        parent = _login(subject="sa:triage", bot_flags=flags)
        d = await delegate(
            parent,
            org=ORG,
            requested={"a": "writer"},
            scoped=True,
            ttl_seconds=3600,
            is_service_account=True,
        )
        token = d.mint("sa:triage-child")
        claims = jwt.decode(token, options={"verify_signature": False})
        assert claims.get("bot_flags") == (
            {"grants_only": True, "grants_only_max_role": "writer"} if flags.grants_only else None
        )
        assert verify_token(token).bot_flags == flags
        assert d.as_auth("sa:triage-child").bot_flags == flags


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
async def test_a_child_of_a_ceiling_bound_call_stays_ceiling_bound(world, bound: bool) -> None:
    """Fails when a token minted under a strict bot's call for a person reads code past the
    bot's roles, or when any other token's child is narrowed to its claim's code reads."""
    world["grants"][(ORG, "a", "alice")] = Role.WRITER
    parent = _scoped()
    if bound:  # as `gateway.effective_auth` makes it for a strict bot acting for alice
        parent = dataclasses.replace(parent, subject="alice", creator="alice", ceiling_bound=True)
    d = await delegate(
        parent,
        org=ORG,
        requested={"a": "viewer"},
        scoped=True,
        ttl_seconds=3600,
        is_service_account=True,
    )
    token = d.mint("sa:child-1")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims.get("ceiling_bound") is (True if bound else None)
    assert verify_token(token).ceiling_bound is bound
    assert d.as_auth("sa:child-1").ceiling_bound is bound


def _delegation_token(**over: Any) -> str:
    """alice's delegation token for the bot `sa:helpdesk` under her consent, a writer in
    `a`."""
    return delegation_token("alice", ORG, ns_roles={"a": "writer"}, jti="deleg-1", **over)


@pytest.mark.asyncio
async def test_a_child_of_a_delegation_token_keeps_its_bot_and_consent_and_dies_with_it(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token minted from a delegation token drops its bot or its consent: the
    child would skip the checks of every request and outlive a revoked consent."""
    parent = verify_token(_delegation_token())
    d = await delegate(
        parent,
        org=ORG,
        requested={"a": "viewer"},
        scoped=True,
        ttl_seconds=60,
        is_service_account=False,
    )
    raw = d.mint("alice")
    child = verify_token(raw)
    assert (child.act, child.delegation_id, child.ceiling_bound) == ("sa:helpdesk", CONSENT, True)
    assert child.parents == (CONSENT, "deleg-1") and child.creator == "alice"
    assert not child.reads_as_creator  # only the exchange mints a reader
    assert d.as_auth("alice").act == "sa:helpdesk"
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({CONSENT}))
    with pytest.raises(TokenError, match="consent behind this token was revoked"):
        verify_token(raw)


@pytest.mark.asyncio
async def test_an_answer_for_a_delegation_token_reads_as_the_person_and_ends_with_the_consent(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat route serves a delegation token that outlives an answer: at its default
    lifetime (300 s) it is refused `token_expires_soon` under the default answer lifetime
    (600 s), and at 900 s the answer's token is minted. That token reads mirrored documents
    as the person, keeps the bot, the consent and the ceiling, and ends with the consent.
    Fails when the answer drops the bot (its tool calls would skip each request's checks)
    or reads mirrors as nobody."""
    from server.assistant.app import runtime
    from server.auth.reader_identity import reader_subject
    from server.core.errors import AuthInsufficientError
    from server.settings import settings

    monkeypatch.setattr(settings, "assistant_enabled", True)
    monkeypatch.setattr(settings, "assistant_answer_ttl_s", 600)
    ttl = settings.auth_delegation_token_ttl_s
    with pytest.raises(AuthInsufficientError) as soon:
        await runtime.authorize(verify_token(_delegation_token(ttl_seconds=ttl)), ORG, "a")
    assert soon.value.extra["reason"] == "token_expires_soon"

    monkeypatch.setattr(settings, "auth_delegation_token_ttl_s", 900)
    ttl = settings.auth_delegation_token_ttl_s
    parent = verify_token(_delegation_token(ttl_seconds=ttl))
    await runtime.authorize(parent, ORG, "a")
    raw, _ = await runtime.answer_token(parent, ORG, ("a",), ["a"], jti=runtime.answer_jti())
    answer = verify_token(raw)
    assert (answer.act, answer.delegation_id) == ("sa:helpdesk", CONSENT)
    assert answer.ceiling_bound and answer.reads_as_creator and reader_subject(answer) == "alice"
    assert answer.ns_roles == (("a", "viewer"),) and CONSENT in answer.parents
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({CONSENT}))
    with pytest.raises(TokenError, match="consent behind this token was revoked"):
        verify_token(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
async def test_an_answer_a_trusted_bot_asks_for_a_person_names_the_bot_and_the_person(
    world, strict: bool
) -> None:
    """Fails when the answer's token drops the bot whose call for alice it serves: under an
    audience its tool calls would read for no bot, so no admission binding the bot would
    apply, and alice would not be among the people an admitted copy must name. A child of
    that token drops the bot, and the answer of a bot's own call or of a call some other
    party makes for alice names none."""
    from server.assistant.app import runtime
    from server.auth import reach
    from server.auth.bot_flags import NO_FLAGS, BotFlags

    world["grants"][(ORG, "a", "sa:desk")] = Role.VIEWER
    flags = BotFlags(acting_for="strict") if strict else NO_FLAGS
    bearer = dataclasses.replace(
        _scoped(), subject="sa:desk", ns_roles=(("a", "viewer"),), bot_flags=flags
    )
    # As `gateway.effective_auth` resolves the bot's call for alice.
    acting = dataclasses.replace(bearer, subject="alice", impersonated_by="sa:desk")
    if strict:
        acting = dataclasses.replace(acting, creator="alice", ceiling_bound=True)

    async def answer_of(caller: AuthInfo) -> AuthInfo:
        raw, _ = await runtime.answer_token(caller, ORG, ("a",), ["a"], jti=runtime.answer_jti())
        return verify_token(raw)

    answer = await answer_of(acting)
    assert (answer.subject, answer.creator, answer.impersonated_by) == (
        "alice",
        "alice",
        "sa:desk",
    )
    r = reach.for_token(answer, ORG)
    assert (r.mode, r.bot, r.person) == ("strict" if strict else "attribution", "desk", "alice")
    child = await delegate(
        answer,
        org=ORG,
        requested={"a": "viewer"},
        scoped=True,
        ttl_seconds=30,
        is_service_account=True,
    )
    assert verify_token(child.mint("alice")).impersonated_by == ""
    assert (await answer_of(bearer)).impersonated_by == ""
    issuer = dataclasses.replace(acting, impersonated_by="https://issuer.example.com")
    assert (await answer_of(issuer)).impersonated_by == ""


@pytest.mark.asyncio
async def test_a_child_of_a_group_consent_token_keeps_its_group_and_dies_with_an_opt_out(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token minted from a group-consent token drops its group: the child
    would read as the person after they left the group."""
    opt_out = "f" * 32
    parent = verify_token(
        _delegation_token(parents=[CONSENT, opt_out], delegation_group="support-team")
    )
    assert parent.delegation_group == "support-team"
    d = await delegate(
        parent,
        org=ORG,
        requested={"a": "viewer"},
        scoped=True,
        ttl_seconds=60,
        is_service_account=False,
    )
    raw = d.mint("alice")
    child = verify_token(raw)
    assert (child.delegation_id, child.delegation_group) == (CONSENT, "support-team")
    assert d.as_auth("alice").delegation_group == "support-team"
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({opt_out}))
    with pytest.raises(TokenError, match="parent"):
        verify_token(raw)


@pytest.mark.asyncio
async def test_a_delegation_token_mints_no_service_account_token(world) -> None:
    message = await _refused(verify_token(_delegation_token()), {"a": "viewer"})
    assert "mints no service-account token" in message


@pytest.mark.parametrize(
    "over",
    [
        {"act": "helpdesk"},  # not a bot's subject
        {"act": "sa:"},
        {"delegation_id": "not-a-consent"},
        {"delegation_id": None},  # a bot without its consent
        {"act": None},  # a consent without its bot
        {"act": None, "delegation_id": None, "delegation_group": "support-team"},  # a group alone
        {"parents": ["f" * 32]},  # the consent is not its parent
        {"parent_subjects": ["sa:other"]},  # nor the bot its parent subject
        {"creator": "bob"},  # reads as another than its subject
        {"ceiling_bound": False},
        {"delegation_group": 7},  # a group that is no name
    ],
)
def test_malformed_delegation_claims_are_refused(over: dict[str, Any]) -> None:
    """Fails when a token that names a bot or a consent without the rest of the delegation
    shape is served: it would read past the checks the shape brings."""
    verify_token(_delegation_token())
    with pytest.raises(TokenError, match="malformed delegation claims"):
        verify_token(_delegation_token(**over))


async def _reaches(token: AuthInfo, ns: str, role: Role = Role.VIEWER, org: str = ORG) -> bool:
    try:
        await authz.check_authorized(token, role, org, ns)
    except PermissionError:
        return False
    return True


async def _refused(parent: AuthInfo, requested: dict[str, str | None], **kw: Any) -> str:
    with pytest.raises(HTTPException) as err:
        await _child(parent, requested, **kw)
    assert err.value.status_code == 403
    return str(err.value.detail["message"])


# ------------------------------------------------------------------ the matrix


@pytest.mark.asyncio
async def test_a_flat_parent_wildcard_child_reaches_only_the_creators_grants(world) -> None:
    """The reported widening: `*` on a flat token used to admit every namespace
    of the org. Now it is the creator's live grants, inside the token's role."""
    child = await _child(_login(), {"*": None})
    assert child.namespaces == ("*",) and child.creator == "alice"
    assert await _reaches(child, "a") and await _reaches(child, "b", Role.WRITER)
    assert not await _reaches(child, "c")  # no grant: the bug
    assert not await _reaches(child, "a", Role.ADMIN)
    assert not await _reaches(child, RESTRICTED)  # restricted must be named
    assert not await _reaches(child, "x", org=OTHER)  # cross-org


@pytest.mark.parametrize("parent", [_scoped, _delegated_list], ids=["scoped", "delegated-list"])
@pytest.mark.asyncio
async def test_a_narrow_parent_with_a_broad_creator_cannot_reach_b(world, parent) -> None:
    assert "b" in await _refused(parent(), {"b": None})
    child = await _child(parent(), {"*": None})  # wildcard stays narrow
    assert child.namespaces == ("a",)
    assert await _reaches(child, "a") and not await _reaches(child, "b")
    assert await context_namespaces(child) == ["a"]


@pytest.mark.asyncio
async def test_named_namespaces_need_the_creators_grant_at_the_role(world) -> None:
    assert "c" in await _refused(_login(), {"c": None})
    assert "admin" in await _refused(_login(roles=(Role.ADMIN,)), {"a": "admin"})
    child = await _child(_login(), {"a": "viewer"}, scoped=True)
    assert child.ns_roles == (("a", "viewer"),)
    assert await _reaches(child, "a") and not await _reaches(child, "a", Role.WRITER)


@pytest.mark.asyncio
async def test_a_sign_in_token_delegates_the_persons_grant_not_its_flat_role(world) -> None:
    """Every sign-in token carries `writer`; on a namespace the person
    administers, the grant decides, as it does at the gate. A delegated or
    scoped parent still caps at its own claim, and a restricted namespace
    needs the role from the token too."""
    world["grants"][(ORG, "a", "alice")] = Role.ADMIN
    child = await _child(_login(), {"a": "admin"}, scoped=True)
    assert child.ns_roles == (("a", "admin"),)
    assert await _reaches(child, "a", Role.ADMIN)
    bare = await _child(_login(), {"a": None}, scoped=True)
    assert bare.ns_roles == (("a", "admin"),)
    for parent in (_delegated_list, _scoped):
        assert "admin" in await _refused(parent(), {"a": "admin"})
        assert "admin" in await _refused(parent(), {"a": "admin"}, scoped=True)
    world["grants"][(ORG, RESTRICTED, "alice")] = Role.ADMIN
    assert "admin" in await _refused(_login(), {RESTRICTED: "admin"}, scoped=True)


@pytest.mark.asyncio
async def test_a_flat_child_keeps_the_sign_in_tokens_role(world) -> None:
    """A flat child's one role also answers an op that names no namespace,
    where the gate reads the flat role alone: it stays inside the parent's."""
    world["grants"][(ORG, "a", "alice")] = Role.ADMIN
    assert "admin" in await _refused(_login(), {"a": "admin"})
    child = await _child(_login(), {"a": None})
    assert child.roles == (Role.WRITER,)
    with pytest.raises(PermissionError):
        await authz.check_authorized(child, Role.ADMIN, ORG, None)
    assert not await _reaches(child, "a", Role.ADMIN)  # its own claim is its ceiling


@pytest.mark.asyncio
async def test_a_namespace_named_beside_star_does_not_lower_the_tokens_role(world) -> None:
    """A `*` token reads through the creator's live grants, which cap every call: a
    namespace named beside it (where it saves, a restricted repository the creator only
    reads) counts at the parent's ceiling, so the token still writes where the creator
    writes."""
    world["grants"][(ORG, RESTRICTED, "alice")] = Role.VIEWER
    child = await _child(_login(), {"a": None, "*": None, RESTRICTED: None})
    assert child.namespaces == ("a", "*", RESTRICTED) and child.roles == (Role.WRITER,)
    assert await _reaches(child, "a", Role.WRITER) and await _reaches(child, "b", Role.WRITER)
    # On the restricted namespace the creator only reads, so does the token, whatever its
    # one role, even with a direct grant of its own there.
    world["grants"][(ORG, RESTRICTED, "sa:bot")] = Role.VIEWER
    assert await _reaches(child, RESTRICTED) and not await _reaches(child, RESTRICTED, Role.WRITER)
    # A role asked for still caps the one role, and without `*` the lowest grant does.
    assert (await _child(_login(), {"*": None, "b": "viewer"})).roles == (Role.VIEWER,)
    assert (await _child(_login(), {"a": None, RESTRICTED: None})).roles == (Role.VIEWER,)


@pytest.mark.asyncio
async def test_beside_star_a_narrow_parent_still_caps_the_role(world) -> None:
    parent = _login(
        namespaces=("a", "b"),
        roles=(),
        ns_roles=(("a", "writer"), ("b", "viewer")),
        is_service_account=True,
        token_id="sc-2",
    )
    child = await _child(parent, {"*": None})
    assert child.namespaces == ("a", "b") and child.roles == (Role.VIEWER,)
    assert not await _reaches(child, "a", Role.WRITER)
    # A role asked for on `*` holds for every namespace it expands into.
    writer = _login(
        namespaces=("a", "b"),
        roles=(),
        ns_roles=(("a", "writer"), ("b", "writer")),
        is_service_account=True,
        token_id="sc-3",
    )
    assert (await _child(writer, {"*": None})).roles == (Role.WRITER,)
    asked = await _child(writer, {"*": "viewer"})
    assert asked.roles == (Role.VIEWER,) and not await _reaches(asked, "a", Role.WRITER)
    beside = await _child(writer, {"a": None, "b": None, "*": "viewer"})
    assert beside.roles == (Role.VIEWER,)


@pytest.mark.asyncio
async def test_a_viewer_flat_parent_delegates_its_subjects_grant_per_namespace(world) -> None:
    """`loom mint-token --roles viewer` for a subject who holds admin: the
    gate admits it as admin on that namespace, so a per-namespace child may be
    admin there; a flat child stays viewer."""
    world["grants"][(ORG, "a", "alice")] = Role.ADMIN
    parent = _login(roles=(Role.VIEWER,))
    child = await _child(parent, {"a": "admin"}, scoped=True)
    assert child.ns_roles == (("a", "admin"),) and await _reaches(child, "a", Role.ADMIN)
    assert (await _child(parent, {"a": None})).roles == (Role.VIEWER,)


@pytest.mark.asyncio
async def test_an_unreadable_classification_keeps_the_token_role_cap(world, monkeypatch) -> None:
    """The restricted predicate fails closed: with the directory unreadable the
    mint stays inside the parent token's role, as the gate would."""
    world["grants"][(ORG, "a", "alice")] = Role.ADMIN

    class _Down(RestrictedDirectory):
        async def is_restricted(self, org: str, ns: str) -> bool:
            raise ClassificationUnavailable("down")

    monkeypatch.setattr(authz, "directory", lambda: _Down())
    assert "admin" in await _refused(_login(), {"a": "admin"}, scoped=True)


@pytest.mark.asyncio
async def test_a_cross_org_child_is_refused(world) -> None:
    assert "org" in await _refused(_login(), {"x": None}, org=OTHER)
    # a parent of `*` claims no org's namespaces, so it mints a child in none, `*` included
    for org in (OTHER, "*"):
        assert "org" in await _refused(_login(org="*"), {"x": None}, org=org)


@pytest.mark.asyncio
async def test_a_restricted_namespace_needs_its_two_factors_and_the_creator(world) -> None:
    child = await _child(_login(), {RESTRICTED: None}, subject="sa:r")
    assert not await _reaches(child, RESTRICTED)  # the token's own direct grant is missing
    world["grants"][(ORG, RESTRICTED, "sa:r")] = Role.VIEWER
    assert await _reaches(child, RESTRICTED)
    del world["grants"][(ORG, RESTRICTED, "alice")]
    assert not await _reaches(child, RESTRICTED)  # creator lost it


@pytest.mark.asyncio
async def test_a_restricted_namespace_outside_ns_write_is_read_only(world) -> None:
    child = _login(
        namespaces=("a", RESTRICTED),
        write_namespaces=("a",),
        creator="alice",
        parents=("login-1",),
        subject="sa:r",
    )
    world["grants"][(ORG, RESTRICTED, "sa:r")] = Role.WRITER
    assert await _reaches(child, RESTRICTED)
    assert not await _reaches(child, RESTRICTED, Role.WRITER)
    assert await _reaches(child, "a", Role.WRITER)


async def _highest(token: AuthInfo, ns: str) -> Role | None:
    """The highest grant role the real gate admits `token` at on `ns`."""
    held = None
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN):
        if await _reaches(token, ns, role):
            held = role
    return held


@pytest.mark.asyncio
async def test_a_group_consent_token_at_admin_holds_writer_at_most_on_a_restricted_namespace(
    world,
) -> None:
    """Fails when a group consent's token, which carries the bot's role (here `admin`),
    administers a restricted namespace where the member holds a direct admin grant: the
    member's own sign-in holds `writer` there, and a token acting for a person never holds
    more. On a standard namespace the same token keeps `admin`, and a primary token, as
    `loom mint-token --subject alice --org o --namespace-role r-secret=admin` mints it,
    keeps its own `admin` on the restricted one: the cap is on tokens acting for a person,
    not on an operator's."""
    world["grants"][(ORG, RESTRICTED, "alice")] = Role.ADMIN
    world["grants"][(ORG, "a", "alice")] = Role.ADMIN
    token = verify_token(
        delegation_token(
            "alice",
            ORG,
            ns_roles={RESTRICTED: "admin", "a": "admin"},
            parents=[CONSENT, "f" * 32],
            delegation_group="support-team",
        )
    )
    assert (token.creator, token.delegation_group) == ("alice", "support-team")
    assert not await _reaches(token, RESTRICTED, Role.ADMIN)
    assert await _highest(token, RESTRICTED) == Role.WRITER
    assert await _highest(token, "a") == Role.ADMIN
    operator = verify_token(
        mint_token(
            subject="alice",
            org=ORG,
            namespaces=[RESTRICTED],
            roles=[],
            ns_roles={RESTRICTED: "admin"},
            is_service_account=False,
            jti="op-1",
        )
    )
    assert not operator.creator
    assert await _highest(operator, RESTRICTED) == Role.ADMIN


@pytest.mark.asyncio
async def test_a_consent_recorded_at_admin_holds_writer_once_the_namespace_is_restricted(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when restricting a namespace leaves a person's consent, recorded at `admin`
    while the namespace was standard (`consent.offered`), administering it: a consent is
    not narrowed when the namespace is restricted, so the gate caps the token's own role."""
    from server.auth import consent, machines

    world["grants"][(ORG, "b", "alice")] = Role.ADMIN

    async def live_roles(m: Any) -> list[tuple[str, str]]:
        return [("b", "admin")]

    monkeypatch.setattr(machines, "live_roles", live_roles)
    recorded = await consent.offered({"name": "helpdesk", "org": ORG}, _login())
    assert recorded == [("b", "admin")]
    token = verify_token(delegation_token("alice", ORG, ns_roles=dict(recorded)))
    assert await _highest(token, "b") == Role.ADMIN

    class _BRestricted(RestrictedDirectory):
        async def is_restricted(self, org: str, ns: str) -> bool:
            return ns in (RESTRICTED, "b")

    monkeypatch.setattr(authz, "directory", lambda: _BRestricted())
    assert not await _reaches(token, "b", Role.ADMIN)
    assert await _highest(token, "b") == Role.WRITER


@pytest.mark.asyncio
async def test_the_creators_grants_are_rechecked_on_every_request(world) -> None:
    child = await _child(_login(), {"*": None}, subject="alice", is_service_account=False)
    assert await _reaches(child, "b")
    del world["grants"][(ORG, "b", "alice")]
    grant_cache.invalidate(ORG, ["alice"])
    assert not await _reaches(child, "b")
    assert await context_namespaces(child) == ["a"]


@pytest.mark.asyncio
async def test_the_subjects_own_grants_do_not_widen_a_delegated_token(world) -> None:
    world["grants"][(ORG, "c", "sa:bot")] = Role.ADMIN
    child = await _child(_login(), {"a": None})
    assert not await _reaches(child, "c")


# ------------------------------------------------------------------ collections

# `col-a` sits under `col-top`; `col-p` holds `col-p-c`.
TOP, COL, PUBLIC_COL, BELOW = "col-top", "col-a", "col-p", "col-p-c"


@pytest.fixture
def memberships(world, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """`world` with collections; grants on them go in `world["grants"]` as on any
    namespace. Returns each subject's group memberships in the org, which start empty."""
    groups: dict[str, list[str]] = {}

    async def tree(org: str) -> sharing.Tree:
        return sharing.Tree(parent={TOP: "", COL: TOP, PUBLIC_COL: "", BELOW: PUBLIC_COL})

    async def groups_of(org: str, subject: str) -> list[str]:
        return groups.get(subject, []) if org == ORG else []

    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return groups


async def _answer_child(requested: dict[str, str | None]) -> AuthInfo:
    """A per-namespace child of alice's sign-in, minted for alice herself as the
    assistant mints an answer's token."""
    return await _child(_login(), requested, scoped=True, subject="alice", is_service_account=False)


@pytest.mark.parametrize(
    ("subject", "namespace"),
    [("group:g", COL), (EVERYONE, COL), ("group:g", TOP)],
    ids=["group", "everyone", "parent-collection"],
)
@pytest.mark.asyncio
async def test_a_child_reaches_a_collection_its_creator_reads_through_another_principal(
    world, memberships, subject: str, namespace: str
) -> None:
    """Fails when the mint or the gate's creator cap counts the creator's own grant rows
    alone: alice reads `col-a` through her group, everyone or the collection above it,
    and so does her child, no further than its claim."""
    memberships["alice"] = ["group:g"]
    world["grants"][(ORG, namespace, subject)] = Role.WRITER
    child = await _answer_child({COL: "viewer"})
    assert child.ns_roles == ((COL, "viewer"),)
    assert await _reaches(child, COL) and not await _reaches(child, COL, Role.WRITER)


@pytest.mark.asyncio
async def test_a_creator_outside_the_group_delegates_nothing_on_its_collection(
    world, memberships
) -> None:
    world["grants"][(ORG, COL, "group:g")] = Role.VIEWER
    memberships["bob"] = ["group:g"]
    refused = await _refused(_login(), {COL: "viewer"}, scoped=True)
    assert "cannot delegate viewer on" in refused and COL in refused


@pytest.mark.asyncio
async def test_an_unreadable_group_refuses_the_collection_and_is_noted(
    world, memberships, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed group read admits the collection, or is not counted as the
    server's failure."""
    world["grants"][(ORG, COL, "group:g")] = Role.VIEWER

    async def down(org: str, subject: str) -> list[str]:
        raise RuntimeError("the group memberships could not be read")

    monkeypatch.setattr(sharing, "groups_of", down)
    fail_closed.reset()
    assert COL in await _refused(_login(), {COL: "viewer"}, scoped=True)
    assert fail_closed.unreadable()


@pytest.mark.asyncio
async def test_a_namespace_that_is_no_collection_takes_the_creators_direct_grant(
    world, memberships, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace that is not a collection is read by the collection rule,
    which would also count a service account's inheritance from its own creator: a
    group grant there admits nothing."""
    memberships["alice"] = ["group:g"]
    world["grants"][(ORG, "team", "group:g")] = Role.VIEWER
    asked: list[str] = []

    async def subject_grant_role(org: str, ns: str, subject: str) -> Role | None:
        asked.append(ns)
        return Role.VIEWER

    monkeypatch.setattr(authz, "subject_grant_role", subject_grant_role)
    assert "team" in await _refused(_login(), {"team": "viewer"}, scoped=True)
    assert asked == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_grants_on")
async def test_a_public_grant_delegates_viewer_on_its_own_collection_alone(
    world, memberships
) -> None:
    """A public row opens only the collection it names, at most to read, whatever role it
    carries: a child of a creator holding nothing else reads `col-p` and no more."""
    world["grants"][(ORG, PUBLIC_COL, PUBLIC)] = Role.ADMIN
    child = await _answer_child({PUBLIC_COL: "viewer"})
    assert await _reaches(child, PUBLIC_COL)
    assert "writer" in await _refused(_login(), {PUBLIC_COL: "writer"}, scoped=True)
    assert BELOW in await _refused(_login(), {BELOW: "viewer"}, scoped=True)


async def context_namespaces(token: AuthInfo) -> list[str]:
    context.set_current_auth(token)
    try:
        return await context.resolve_my_namespaces(ORG)
    finally:
        context.set_current_auth(None)


# ------------------------------------------------------ revocation and accounts


@pytest.mark.asyncio
async def test_revoking_the_parent_kills_the_child_and_the_grandchild(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = await _child(_login(), {"*": None})
    grandchild = await _child(child, {"*": None})
    assert grandchild.parents == ("login-1", child.token_id)
    assert grandchild.creator == "alice"
    d = await delegate(
        child,
        org=ORG,
        requested={"a": None},
        scoped=False,
        ttl_seconds=None,
        is_service_account=True,
    )
    raw_grandchild = d.mint("sa:g")
    verify_token(raw_grandchild)
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"login-1"}))
    with pytest.raises(TokenError, match="parent"):
        verify_token(raw_grandchild)


@pytest.mark.asyncio
async def test_ending_a_third_party_clients_session_kills_what_it_minted(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    exp = int(time.time()) + 3600

    async def minted(parent: AuthInfo) -> str:
        d = await delegate(
            parent,
            org=ORG,
            requested={"a": None},
            scoped=False,
            ttl_seconds=None,
            is_service_account=True,
        )
        return d.mint("sa:bot")

    third_party = await minted(_login(session_id="fam-mcp", expires_at=exp))
    own = await minted(_login(session_id="fam-cli", first_party=True, expires_at=exp))
    assert verify_token(third_party).parents == ("login-1", "fam-mcp")
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"fam-mcp", "fam-cli"}))
    with pytest.raises(TokenError, match="parent"):
        verify_token(third_party)
    assert verify_token(own).parents == ("login-1",)  # outlives the session it came from


@pytest.mark.asyncio
async def test_a_child_asked_to_end_with_the_session_ends_at_sign_out(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The assistant's per-answer token: a dashboard session's child that a sign-out ends.
    parent = _login(session_id="fam-ui", first_party=True, expires_at=int(time.time()) + 3600)
    d = await delegate(
        parent,
        org=ORG,
        requested={"a": "viewer"},
        scoped=True,
        ttl_seconds=600,
        is_service_account=False,
        ends_with_session=True,
    )
    raw = d.mint("alice", consumer="loom-assistant")
    assert verify_token(raw).parents == ("login-1", "fam-ui")
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"fam-ui"}))
    with pytest.raises(TokenError, match="parent"):
        verify_token(raw)


@pytest.mark.asyncio
async def test_a_third_party_session_counts_toward_the_chain_limit(world) -> None:
    exp = int(time.time()) + 3600
    seven = tuple(f"t{i}" for i in range(7))  # with the parent's own id: 8 ancestors
    own = _login(parents=seven, session_id="fam-cli", first_party=True, expires_at=exp)
    assert len((await _child(own, {"a": None})).parents) == 8
    third_party = _login(parents=seven, session_id="fam-mcp", expires_at=exp)
    assert "limited to 8 ancestors" in await _refused(third_party, {"a": None})


@pytest.mark.asyncio
async def test_revoking_the_creator_kills_the_child(world, monkeypatch: pytest.MonkeyPatch) -> None:
    d = await delegate(
        _login(),
        org=ORG,
        requested={"a": None},
        scoped=False,
        ttl_seconds=None,
        is_service_account=True,
    )
    raw = d.mint("sa:bot")
    monkeypatch.setattr(revocation, "_revoked_before", {"alice": int(time.time()) + 10})
    with pytest.raises(TokenError, match="creator"):
        verify_token(raw)
    # a cutoff before the child was minted spares it
    monkeypatch.setattr(revocation, "_revoked_before", {"alice": int(time.time()) - 10})
    assert verify_token(raw).creator == "alice"


@pytest.mark.asyncio
async def test_a_disabled_account_kills_the_child(world) -> None:
    child = await _child(_login(), {"*": None})
    world["active"] = False
    assert not await _reaches(child, "a")
    with pytest.raises(PermissionError):
        await authz.check_authorized(child, Role.VIEWER, ORG, None)
    assert await context_namespaces(child) == []


class _AccountCH:
    def __init__(self, row: dict[str, int] | None, fail: bool = False) -> None:
        self.row, self.fail, self.reads = row, fail, 0

    async def query_one(self, sql: str, params: Any = None) -> dict[str, int] | None:
        self.reads += 1
        if self.fail:
            raise RuntimeError("down")
        return self.row


async def _no_aliases(org: str, subject: str, **k: Any) -> list[str]:
    return [subject]


@pytest.mark.parametrize(
    ("row", "fail", "active", "best"),
    [
        ({}, False, True, None),  # an operator subject owns and holds nothing
        ({"owned": 2, "owned_live": 1, "granted": 1, "best_rank": 2}, False, True, Role.WRITER),
        ({"owned": 2, "owned_live": 0, "granted": 1, "best_rank": 2}, False, False, Role.WRITER),
        ({"granted": 3, "best_rank": 0}, False, False, None),  # every grant revoked
        (None, True, False, None),  # unreadable: closed
    ],
)
@pytest.mark.asyncio
async def test_creator_account_active(
    monkeypatch: pytest.MonkeyPatch, row, fail, active, best
) -> None:
    ch = _AccountCH(row, fail)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _no_aliases)
    delegation._account_active.clear()
    assert await delegation.creator_account_active(ORG, "alice") is active
    assert await delegation.creator_account_active(ORG, "alice") is active
    assert await delegation.creator_best_grant(ORG, "alice") == best
    assert ch.reads == (3 if fail else 1)  # a good answer is cached, a failure is not


class _TablesCH:
    """loom.namespaces and loom.namespace_grants as the latest row per key:
    what release_claim reads and writes, and what the account query counts."""

    def __init__(self) -> None:
        self.namespaces: dict[tuple[str, str], dict[str, Any]] = {}
        self.grants: dict[tuple[str, str, str], dict[str, Any]] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], **k: Any) -> None:
        for r in rows:
            if table == "loom.namespaces":
                self.namespaces[(r["org"], r["namespace"])] = dict(r)
            else:
                self.grants[(r["org"], r["namespace"], r["subject"])] = dict(r)

    async def query_all(self, sql: str, params: Any = None, **k: Any) -> list[dict[str, Any]]:
        return [  # release_claim's live grants on one namespace
            g
            for (org, ns, _), g in self.grants.items()
            if (org, ns) == (params["org"], params["ns"]) and g["revoked_at"] is None
        ]

    async def query_one(self, sql: str, params: Any = None, **k: Any) -> dict[str, Any] | None:
        if "SELECT *" in sql:
            return self.namespaces.get((params["org"], params["ns"]))
        # The account statement matches an owner against `owners` and a grant's subject
        # against `holders`. One that binds neither counts nothing and reads as an active
        # account, which fails each case; a raise here would read as a disabled one.
        owned = [
            n
            for (org, _), n in self.namespaces.items()
            if org == params["org"] and n["owner_email"].lower() in params.get("owners", ())
        ]
        held = [
            g
            for (org, _, sub), g in self.grants.items()
            if org == params["org"]
            and sub.lower() in params.get("holders", ())
            and g.get("status", "active") == "active"
        ]
        rank = {"admin": 3, "writer": 2, "viewer": 1}
        live = [rank.get(g["role"], 0) for g in held if g["revoked_at"] is None]
        return {
            "owned": len(owned),
            "owned_live": sum(1 for n in owned if n["active"]),
            "granted": len(held),
            "best_rank": max(live, default=0),
        }


@pytest.mark.asyncio
async def test_a_claim_release_disables_the_creator(monkeypatch: pytest.MonkeyPatch) -> None:
    """release_claim blanks owner_email and tombstones every grant; the
    account check must still read the released creator as disabled."""
    from server.identity.app.claim_release import release_claim

    ch = _TablesCH()
    await ch.insert(
        "loom.namespaces",
        [
            {
                "org": ORG,
                "namespace": "a",
                "owner_email": "alice",
                "contact_email": "a@x",
                "password_hash": "h",
                "active": True,
                "description": "",
                "updated_at": None,
            }
        ],
    )
    await ch.insert(
        "loom.namespace_grants",
        [
            {
                "org": ORG,
                "namespace": "a",
                "subject": "alice",
                "role": "admin",
                "granted_by": "alice",
                "revoked_at": None,
                "status": "active",
                "expires_at": None,
                "reason": "",
            }
        ],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _no_aliases)
    delegation._account_active.clear()
    assert await delegation.creator_account_active(ORG, "alice") is True
    await release_claim(org=ORG, namespace="a", reason="", actor_subject="op", ch=ch)
    released = ch.namespaces[(ORG, "a")]
    assert released["owner_email"] == ""
    # The handle-to-email binding the claim cap reads is kept, for that cap alone.
    assert released["released_aliases"] == ["a@x", "alice"]
    delegation._account_active.clear()
    assert await delegation.creator_account_active(ORG, "alice") is False


@pytest.mark.asyncio
async def test_an_owner_stored_under_the_email_alias_is_the_same_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _TablesCH()
    ch.namespaces[(ORG, "a")] = {"org": ORG, "owner_email": "alice@x", "active": False}

    async def aliases(org: str, subject: str, **k: Any) -> list[str]:
        return ["alice", "alice@x"]

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", aliases)
    delegation._account_active.clear()
    assert await delegation.creator_account_active(ORG, "alice") is False  # deactivated


@pytest.mark.asyncio
async def test_the_account_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _AccountCH({})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _no_aliases)
    monkeypatch.setattr(delegation._account_active, "_maxsize", 3)
    for i in range(10):
        await delegation.creator_account_active(ORG, f"c{i}")
    assert len(delegation._account_active) <= 3


@pytest.mark.asyncio
async def test_past_its_cap_the_least_recent_account_reads_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _AccountCH({})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _no_aliases)
    monkeypatch.setattr(delegation._account_active, "_maxsize", 2)
    for creator in ("a", "b", "a", "c"):
        await delegation.creator_account_active(ORG, creator)
    assert ch.reads == 3  # the second check of a is a hit
    await delegation.creator_account_active(ORG, "a")
    await delegation.creator_account_active(ORG, "c")
    assert ch.reads == 3
    await delegation.creator_account_active(ORG, "b")
    assert ch.reads == 4


@pytest.mark.asyncio
async def test_an_account_read_is_kept_its_ttl_from_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    now = [1000.0]

    class _Slow(_AccountCH):
        async def query_one(self, sql: str, params: Any = None) -> dict[str, int] | None:
            now[0] += 10.0
            return await super().query_one(sql, params)

    ch = _Slow({})
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(settings, "jwt_revocation_cache_ttl_seconds", 30.0)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _no_aliases)
    await delegation.creator_account_active(ORG, "a")
    now[0] += 19.9
    assert (ORG, "a") in delegation._account_active
    now[0] += 0.2
    assert (ORG, "a") not in delegation._account_active


@pytest.mark.asyncio
async def test_another_orgs_request_is_refused_before_any_account_read(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def account_active(org: str, creator: str) -> bool:
        reads.append(org)
        return True

    child = await _child(_login(), {"*": None})
    monkeypatch.setattr(delegation, "creator_account_active", account_active)
    for org in ("evil-1", "evil-2"):
        with pytest.raises(
            PermissionError, match="^token is for another org: the token's org is 'o'$"
        ):
            await authz.check_authorized(child, Role.VIEWER, org, "a")
    assert reads == []


@pytest.mark.asyncio
async def test_an_org_level_write_rechecks_the_creators_grants(world) -> None:
    child = await _child(_login(), {"*": None})
    await authz.check_authorized(child, Role.WRITER, ORG, None)
    await authz.check_authorized(child, Role.VIEWER, ORG, None)
    for key in [k for k in world["grants"] if k[0] == ORG]:
        del world["grants"][key]
    with pytest.raises(PermissionError, match="no grant"):
        await authz.check_authorized(child, Role.WRITER, ORG, None)
    await authz.check_authorized(child, Role.VIEWER, ORG, None)  # reads stay namespace-gated


@pytest.mark.asyncio
async def test_revoking_a_service_account_by_subject_kills_its_children(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard revokes a service account by its `sa_subject`."""
    sa = await _child(_login(), {"a": None}, subject="sa:parent", scoped=True)
    child = await _child(sa, {"a": None}, subject="sa:child", scoped=True)
    assert child.parent_subjects == ("alice", "sa:parent")
    d = await delegate(
        child,
        org=ORG,
        requested={"a": None},
        scoped=True,
        ttl_seconds=None,
        is_service_account=True,
    )
    raw_grandchild = d.mint("sa:grandchild")
    raw_child = (
        await delegate(
            sa,
            org=ORG,
            requested={"a": None},
            scoped=True,
            ttl_seconds=None,
            is_service_account=True,
        )
    ).mint("sa:child2")
    verify_token(raw_grandchild)
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"sa:parent"}))
    for raw in (raw_child, raw_grandchild):
        with pytest.raises(TokenError, match="parent"):
            verify_token(raw)


def _old_sa(now: int) -> AuthInfo:
    """sa:old, delegated from alice two hours ago and issued an hour ago."""
    return _login(
        subject="sa:old",
        creator="alice",
        parents=("login-1",),
        parent_subjects=("alice",),
        parent_iats=(now - 7200,),
        token_id="old-1",
        issued_at=now - 3600,
    )


async def _mint_from(parent: AuthInfo, subject: str) -> str:
    d = await delegate(
        parent,
        org=ORG,
        requested={"a": None},
        scoped=False,
        ttl_seconds=None,
        is_service_account=True,
    )
    return d.mint(subject)


@pytest.mark.asyncio
async def test_an_ancestor_cutoff_is_judged_by_the_ancestors_own_iat(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent issued before a cutoff dies, and so do its child and grandchild
    even though both were issued after it."""
    now = int(time.time())
    child = verify_token(await _mint_from(_old_sa(now), "sa:child"))
    assert child.parent_iats == (now - 7200, now - 3600)
    raw_child = await _mint_from(_old_sa(now), "sa:c")
    raw_grandchild = await _mint_from(child, "sa:g")
    monkeypatch.setattr(revocation, "_revoked_before", {"sa:old": now - 60})
    for raw in (raw_child, raw_grandchild):
        with pytest.raises(TokenError, match="parent") as refused:
            verify_token(raw)
        # A revoked principal gets no new token either, so the next step names both.
        assert str(refused.value).endswith(
            "is revoked; get a new token, or ask an org admin if a new one is refused too"
        )
    # the creator's cutoff is judged by the root's iat
    monkeypatch.setattr(revocation, "_revoked_before", {"alice": now - 5000})
    with pytest.raises(TokenError, match="creator"):
        verify_token(raw_grandchild)


@pytest.mark.asyncio
async def test_an_ancestor_issued_after_the_cutoff_survives_it(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    raw = await _mint_from(_old_sa(now), "sa:c")
    monkeypatch.setattr(revocation, "_revoked_before", {"sa:old": now - 4000, "alice": now - 8000})
    assert verify_token(raw).parent_subjects == ("alice", "sa:old")


@pytest.mark.parametrize("iats", [None, [1, 2], ["1"], [True]])
def test_parent_subjects_without_aligned_parent_iats_are_refused(world, iats: Any) -> None:
    raw = mint_token(
        subject="sa:x",
        org=ORG,
        namespaces=["a"],
        roles=["writer"],
        parents=["p-1"],
        parent_subjects=["alice"],
        parent_iats=iats,
        creator="alice",
    )
    with pytest.raises(TokenError, match="parent_iats"):
        verify_token(raw)


@pytest.mark.asyncio
async def test_a_parent_without_an_issue_time_cannot_delegate(world) -> None:
    assert "issue time" in await _refused(_login(issued_at=None), {"a": None})


@pytest.mark.asyncio
async def test_a_known_creator_grant_is_used_and_the_lookup_is_memoised(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = await _child(_login(), {"*": None})
    reads: list[str] = []

    async def counting(org: str, ns: str, subject: str) -> Role | None:
        reads.append(ns)
        return world["grants"].get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", counting)
    await authz.check_authorized(child, Role.VIEWER, ORG, "c", known_grant=Role.VIEWER)
    assert reads == []
    context.set_current_auth(child)
    try:
        for _ in range(3):
            await authz.check_authorized(child, Role.VIEWER, ORG, "a")
    finally:
        context.set_current_auth(None)
    assert reads == ["a"]


@pytest.mark.asyncio
async def test_ttl_days_rounds_up(world) -> None:
    d = await delegate(
        _login(),
        org=ORG,
        requested={"a": None},
        scoped=False,
        ttl_seconds=3600,
        is_service_account=True,
    )
    assert d.ttl_days == 1


def test_the_revocation_stale_limit_must_exceed_the_refresh_interval() -> None:
    from pydantic import ValidationError

    from server.settings.catalog import AuthSettings

    with pytest.raises(ValidationError, match="MAX_STALE"):
        AuthSettings(jwt_revocation_cache_ttl_seconds=60, jwt_revocation_max_stale_seconds=60)
    AuthSettings(jwt_revocation_cache_ttl_seconds=30, jwt_revocation_max_stale_seconds=600)


# ------------------------------------------------------------- expiry and type


@pytest.mark.asyncio
async def test_expiry_defaults_and_never_outlives_the_parent(world) -> None:
    now = int(time.time())
    child = await _child(_login(), {"a": None})
    assert child.expires_at is not None
    assert abs(child.expires_at - (now + DEFAULT_TTL_DAYS * DAY)) < 5
    short = _login(expires_at=now + 3600)
    clipped = await _child(short, {"a": None}, ttl_seconds=30 * DAY)
    assert clipped.expires_at is not None and clipped.expires_at <= now + 3600 + 1
    assert "expired" in await _refused(_login(expires_at=now - 1), {"a": None})


@pytest.mark.parametrize("role", ["org_admin", "platform_admin"])
@pytest.mark.asyncio
async def test_org_wide_roles_are_never_delegated(world, role: str) -> None:
    """Fails when a platform admin's sign-in hands its platform role to a child, or a token
    holding the platform role alone delegates a tenant role it does not hold."""
    boss = _login(roles=(Role.WRITER, Role.PLATFORM_ADMIN))
    assert "never delegated" in await _refused(boss, {"a": role})
    child = await _child(boss, {"*": None})
    assert child.roles == (Role.WRITER,)  # the member role alone
    operator = _login(roles=(Role.PLATFORM_ADMIN,))
    assert "cannot delegate" in await _refused(operator, {"*": None})


@pytest.mark.asyncio
async def test_a_service_account_mints_only_service_accounts(world) -> None:
    sa = _login(subject="sa:x", is_service_account=True, creator="alice", namespaces=("*",))
    assert "service-account" in await _refused(sa, {"a": None}, is_service_account=False)
    assert (await _child(sa, {"a": None})).is_service_account


@pytest.mark.asyncio
async def test_the_chain_is_bounded(world) -> None:
    deep = _login(creator="alice", namespaces=("*",), parents=tuple(f"p{i}" for i in range(8)))
    assert "chain" in await _refused(deep, {"a": None})


@pytest.mark.asyncio
async def test_read_scope_and_write_namespaces_are_inherited(world) -> None:
    parent = _login(read_scope="own_user", read_user_id="u1", write_namespaces=("a",))
    child = await _child(parent, {"*": None})
    assert (child.read_scope, child.read_user_id, child.write_namespaces) == (
        "own_user",
        "u1",
        ("a",),
    )
    assert await _reaches(child, "a", Role.WRITER) and not await _reaches(child, "b", Role.WRITER)


@pytest.mark.asyncio
async def test_a_flat_child_writes_only_inside_its_own_namespaces(world) -> None:
    """A child inherits its parent's write claim whole; its own namespaces still bound
    where it writes."""
    parent = _login(namespaces=("a", "b"), write_namespaces=("a", "b"))
    child = await _child(parent, {"a": None})
    assert child.namespaces == ("a",) and child.write_namespaces == ("a", "b")
    # A token it mints is held there too: a per-namespace writer on b is refused.
    assert "b" in await _refused(child, {"b": "writer"}, scoped=True)
    assert await _reaches(child, "a", Role.WRITER)
    assert not await _reaches(child, "b", Role.WRITER)


@pytest.mark.asyncio
async def test_a_scoped_child_cannot_write_outside_the_parents_write_claim(world) -> None:
    """Reads a and b, writes only a: a scoped writer child for b is refused at
    mint, one naming no role on b is minted viewer there, and one that carries
    writer on b anyway is refused writing b."""
    parent = _login(
        creator="alice", parents=("login-1",), namespaces=("a", "b"), write_namespaces=("a",)
    )
    assert not await _reaches(parent, "b", Role.WRITER)
    assert "b" in await _refused(parent, {"b": "writer"}, scoped=True)
    child = await _child(parent, {"a": None, "b": None}, scoped=True)
    assert child.ns_roles == (("a", "writer"), ("b", "viewer")), child.ns_roles
    assert child.write_namespaces == ("a",)
    assert await _reaches(child, "b") and not await _reaches(child, "b", Role.WRITER)
    # From a primary token with a write claim (only `mint_token(write_namespaces=…)` makes
    # one) the child takes the person's grant on b; the claim it inherits refuses its writes.
    signed_in = await _child(
        _login(namespaces=("a", "b"), write_namespaces=("a",)), {"b": "writer"}, scoped=True
    )
    assert signed_in.ns_roles == (("b", "writer"),) and signed_in.write_namespaces == ("a",)
    assert await _reaches(signed_in, "b") and not await _reaches(signed_in, "b", Role.WRITER)
    minted = _login(
        roles=(),
        ns_roles=(("a", "writer"), ("b", "writer")),
        namespaces=("a", "b"),
        write_namespaces=("a",),
        creator="alice",
        parents=("dl-1",),
        subject="sa:bot",
    )
    assert await _reaches(minted, "a", Role.WRITER)
    assert not await _reaches(minted, "b", Role.WRITER)


@pytest.mark.asyncio
async def test_a_primary_scoped_token_writes_by_its_role_map(world) -> None:
    token = _login(roles=(), ns_roles=(("a", "writer"), ("b", "viewer")), namespaces=("a", "b"))
    assert await _reaches(token, "a", Role.WRITER)
    assert await _reaches(token, "b") and not await _reaches(token, "b", Role.WRITER)
    bound = _login(**{**token.__dict__, "write_namespaces": ("b",)})
    assert not await _reaches(bound, "a", Role.WRITER)


def _claim(**kw: Any) -> delegation.Delegated:
    """The claims of a token about to be minted."""
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": ["a", "b", "c"],
        "roles": [],
        "ns_roles": None,
        "write_namespaces": None,
        "read_scope": "",
        "read_user_id": "",
        "ttl_seconds": None,
        "parents": [],
        "parent_subjects": [],
        "parent_iats": [],
        "creator": "",
        "is_service_account": True,
    }
    return delegation.Delegated(**{**base, **kw})


def test_writable_namespaces_answers_the_listed_names_writes_answers() -> None:
    """`writes` is `ceiling_role` at write for one name; `writable_namespaces` answers it
    for every listed name, for each shape of claim."""
    answers: set[str] = set()
    for namespaces, roles, ns_roles, creator, write_claim in itertools.product(
        # A list, one that names `a` twice, and one that lists `*`.
        (["a", "b", "c"], ["a", "b", "a"], ["a", "*"]),
        # None, each one alone, and two in both orders: the highest of a list counts.
        (
            [],
            ["viewer"],
            ["writer"],
            ["admin"],
            ["platform_admin"],
            ["viewer", "admin"],
            ["admin", "viewer"],
        ),
        (
            None,  # flat
            {"a": "viewer", "b": "writer", "c": "admin"},
            # Entries that are no grant role, `c` left out, and one that names `*`.
            {"a": " Writer ", "b": "owner"},
            {"a": "org_admin", "b": "writer", "*": "writer"},
        ),
        ("", "alice"),
        (None, ["a", "x"], ["b", "*"]),
    ):
        claim = _claim(
            namespaces=namespaces,
            roles=roles,
            ns_roles=ns_roles,
            creator=creator,
            write_namespaces=write_claim,
        )
        expected = {ns for ns in claim.namespaces if claim.writes(ns)}
        assert set(claim.writable_namespaces()) == expected, claim
        listed = set(claim.namespaces)
        answers.add("none" if not expected else "all" if expected == listed else "some")
    # The table holds each answer: an equality between two empty sets alone proves nothing.
    assert answers == {"none", "some", "all"}


@pytest.mark.parametrize("scoped", [False, True], ids=["flat", "ns_roles"])
def test_writable_namespaces_builds_one_identity_and_asks_no_claim_reader(
    monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    """One identity a call, and no reader that walks a claim once for each name asked."""
    named = [f"team-{i:02d}" for i in range(20)]
    claim = _claim(
        namespaces=named,
        roles=[] if scoped else ["writer"],
        ns_roles=dict.fromkeys(named, "writer") if scoped else None,
        write_namespaces=named[::2],
        creator="alice",
    )
    calls: list[str] = []

    def record(owner: Any, name: str) -> None:
        """Stand in for `owner.name` with a recorder that answers the real function."""
        real = getattr(owner, name)

        def stand_in(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, stand_in)

    record(delegation.Delegated, "as_auth")
    record(delegation, "ceiling_role")
    for reader in ("effective_role", "can_access", "can_write"):
        record(AuthorizationClaims, reader)
    assert claim.writable_namespaces() == frozenset(named[::2])
    assert calls == ["as_auth"]
    # The recorders are the readers `writes` asks. For one name it reaches `ceiling_role`,
    # which reads the write claim and, by the shape of the claim, the role map or the list.
    calls.clear()
    assert claim.writes(named[0])
    reader = "effective_role" if scoped else "can_access"
    assert set(calls) == {"as_auth", "ceiling_role", "can_write", reader}


async def test_the_dev_mode_parent_is_a_flat_writer() -> None:
    from server.identity.app import me_service_accounts

    parent = await me_service_accounts.dev_parent(
        SimpleNamespace(headers={}), {"subject": "d", "org": "g"}
    )
    assert (parent.subject, parent.org, parent.roles, parent.creator) == (
        "d",
        "g",
        (Role.WRITER,),
        "",
    )


@pytest.mark.parametrize("raw", [True, 1.9, "7", float("inf"), float("nan"), [7], -1, 3651])
def test_ttl_days_must_be_an_integer_in_range(raw: Any) -> None:
    from server.identity.app.me_service_accounts import parse_ttl_days

    with pytest.raises(HTTPException) as err:
        parse_ttl_days(raw)
    assert err.value.status_code == 422


def test_ttl_days_accepts_an_integral_number() -> None:
    from server.identity.app.me_service_accounts import parse_ttl_days

    assert parse_ttl_days(7) == parse_ttl_days(7.0) == 7 * 86400
    assert parse_ttl_days(None) is None
    assert parse_ttl_days(0) == 0  # never expires


@pytest.mark.parametrize(
    ("revoked", "refused"),
    [
        ({"alice": None}, True),  # revoked outright: SCIM's deactivation, or revoke-token
        ({"alice": 2**40}, True),  # a cutoff past the parent's issue time
        ({"alice": 1}, False),  # a cutoff before it: the parent was made after
        ({"login-1": None}, True),  # an ancestor token revoked
        ({}, False),
    ],
)
async def test_a_mint_reads_the_parents_revocations_from_the_store(
    world, monkeypatch, revoked: dict[str, int | None], refused: bool
) -> None:
    # A replica whose snapshot is behind takes the parent at the gate; the mint must not.
    monkeypatch.setattr(delegation, "_refuse_a_revoked_parent", _REFUSE_A_REVOKED_PARENT)
    asked: list[list[str]] = []

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        asked.append(subjects)
        return {s: c for s, c in revoked.items() if s in subjects}

    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    if refused:
        with pytest.raises(HTTPException) as e:
            await _child(_delegated_list(), {"a": None})
        assert e.value.status_code == 401
    else:
        await _child(_delegated_list(), {"a": None})
    assert asked == [["alice", "dl-1", "login-1"]]  # the subject, this token, its ancestor


async def test_a_mint_judges_each_ancestor_by_its_own_issue_time(world, monkeypatch) -> None:
    monkeypatch.setattr(delegation, "_refuse_a_revoked_parent", _REFUSE_A_REVOKED_PARENT)
    now = int(time.time())
    parent = _login(
        subject="sa:mid",
        creator="alice",
        token_id="t2",
        parents=("t1",),
        parent_subjects=("sa:root",),
        parent_iats=(now - 100,),
        issued_at=now,
    )

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        return {"sa:root": now - 50}  # narrowed after the root ancestor was issued

    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    with pytest.raises(HTTPException) as e:
        await _child(parent, {"a": None})
    assert e.value.status_code == 401
    assert e.value.detail["message"] == (
        "this token or one it was made from is revoked; get a new token, or ask an org admin "
        "if a new one is refused too"
    )


async def test_a_mint_from_an_ended_sign_in_session_is_refused(world, monkeypatch) -> None:
    # A logout ends a first-party session too; a stale replica still takes its token.
    monkeypatch.setattr(delegation, "_refuse_a_revoked_parent", _REFUSE_A_REVOKED_PARENT)

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        return {}

    async def revoked_outright(jti: str) -> bool:
        return jti == "sess-1"

    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    monkeypatch.setattr(revocation, "revoked_outright", revoked_outright)
    parent = _login(session_id="sess-1", first_party=True)
    with pytest.raises(HTTPException) as e:
        await _child(parent, {"a": None})
    assert e.value.status_code == 401


async def test_a_mint_whose_revocation_read_fails_mints_nothing(world, monkeypatch) -> None:
    monkeypatch.setattr(delegation, "_refuse_a_revoked_parent", _REFUSE_A_REVOKED_PARENT)

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        raise RuntimeError("ClickHouse is away")

    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    with pytest.raises(RuntimeError):  # the caller's error: no child, no saved row
        await _child(_delegated_list(), {"a": None})
