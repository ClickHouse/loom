"""A content read's audience (`server.auth.reach`): how it is spelled, when it narrows,
what each audience reads, how a request resolves it, and the withheld state a request
shares with its own tasks and with no other request."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import aliases, bot_flags, reach, sharing
from server.auth.bot_flags import BotFlags
from server.auth.directory import ClassificationUnavailable
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.core import grant_cache, instances
from server.core.errors import (
    AudienceRequestError,
    AuthInsufficientError,
    BackendUnavailableError,
    ValidationError,
)
from server.core.grant_cache import GrantMap
from server.core.principals import EVERYONE, PUBLIC
from server.identity.app import namespace_classification
from server.identity.app.directory import IdentityDirectory
from server.settings import settings
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import principal

ORG = "acme"


@pytest.mark.parametrize(
    ("text", "kind", "name", "sent"),
    [
        ("", "self", "", ""),
        ("   ", "self", "", ""),
        ("everyone", "everyone", "", "everyone"),
        (" PUBLIC ", "public", "", "public"),
        ("group:finance", "group", "finance", "group:finance"),
        ("group:Finance", "group", "finance", "group:finance"),
        ("user:alice", "user", "alice", "user:alice"),
        ("user:Alice@Example.com", "user", "alice@example.com", "user:alice@example.com"),
    ],
)
def test_each_spelling_reads_as_its_audience(text: str, kind: str, name: str, sent: str) -> None:
    audience = reach.parse_audience(text)
    assert (audience.kind, audience.name, audience.sent) == (kind, name, sent)
    assert audience.echo() == (sent or None)


@pytest.mark.parametrize(
    "text",
    [
        "group:",
        "user:",
        "agent:x",
        "*",
        "user:a@b@c",
        "group:a b",
        "user:" + "a" * 250 + "@example.com",
        "group:" + "a" * 315,
    ],
)
def test_a_spelling_that_names_no_audience_is_refused(text: str) -> None:
    with pytest.raises(ValidationError) as refused:
        reach.parse_audience(text)
    assert refused.value.extra == {"reason": "audience_unresolved", "field": "audience"}


def test_the_wire_names_the_resolved_principal_and_the_echo_the_spelling() -> None:
    audience = reach.Audience("user", name="alice", sent="user:alice@example.com")
    assert audience.wire() == "user:alice"
    assert audience.echo() == "user:alice@example.com"
    assert reach.SELF.wire() == "" and reach.SELF.echo() is None
    assert reach.Audience("group", name="g").principals() == ("group:g", EVERYONE, PUBLIC)
    assert reach.Audience("public", sent="public").principals() == (PUBLIC,)


_ALICE = reach.Audience("user", name="alice", sent="user:alice")


@pytest.mark.parametrize(
    ("audience", "person", "mode", "narrowed"),
    [
        (reach.SELF, "alice", "own", False),
        (_ALICE, "alice", "own", False),
        (_ALICE, "alice", "delegated", False),
        (_ALICE, "alice", "strict", False),
        (_ALICE, "alice", "attribution", True),
        (reach.SELF, "alice", "attribution", False),
        (reach.Audience("user", name="bob", sent="user:bob"), "alice", "own", True),
        (_ALICE, "", "own", True),
        (reach.Audience("group", name="g", sent="group:g"), "alice", "own", True),
        (reach.Audience("everyone", sent="everyone"), "alice", "own", True),
    ],
)
def test_only_an_audience_other_than_the_person_read_as_narrows(
    audience: reach.Audience, person: str, mode: reach.Mode, narrowed: bool
) -> None:
    resolved = reach.Reach(org=ORG, mode=mode, person=person, audience=audience)
    assert resolved.narrowed is narrowed


class _Directory(IdentityDirectory):
    """The org's directory, with the branches that take their trunk's readers and the
    repositories each audience grant names. It subclasses the real directory on purpose,
    so its org-readable repositories come from the real `org_readable_code_namespaces`,
    run over the `config_entries` and `restricted_set` the `org` fixture patches; that
    method reads no instance state. It counts the walks of trunks' branches."""

    def __init__(
        self,
        branches: dict[str, tuple[str, ...]],
        granted: dict[str, set[str]] | None = None,
    ) -> None:
        self.branches, self.granted = branches, granted or {}
        self.asked: list[tuple[str, ...]] = []
        self.walks = 0

    def inheriting_branches(self, org: str, trunks: Iterable[str]) -> dict[str, tuple[str, ...]]:
        self.walks += 1
        return {trunk: self.branches[trunk] for trunk in trunks if trunk in self.branches}

    async def audience_granted(self, org: str, grants: Collection[str]) -> frozenset[str]:
        self.asked.append(tuple(grants))
        return frozenset(ns for g in grants for ns in self.granted.get(g, set()))

    async def trunk_of(self, org: str, namespace: str) -> str:
        return next((t for t, branches in self.branches.items() if namespace in branches), "")


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The org's tree, groups, grants, aliases and repositories, served without a store:
    `readable` the configured org-readable entries, `restricted` the namespaces the
    directory rows restrict (None: the directory cannot be read)."""
    state: dict[str, Any] = {
        "tree": sharing.Tree(parent={"col-p": "", "col-p-child": "col-p", "col-k": ""}),
        "groups": {"alice": ["group:g"]},
        "grants": {},
        "spellings": {"alice": ["alice", "alice@example.com"]},
        "readable": ["repo-open"],
        "restricted": frozenset(),
        "directory": _Directory({"repo-open": ("repo-open@release",)}),
    }

    async def _tree(o: str) -> sharing.Tree:
        return state["tree"]

    async def _groups(o: str, subject: str) -> list[str]:
        return state["groups"].get(subject, [])

    async def _map(o: str, subject: str) -> GrantMap:
        return GrantMap(ranks=state["grants"].get(subject, {}))

    async def _spellings(o: str, handle: str) -> list[str]:
        return state["spellings"].get(handle, [handle])

    def _entries() -> list[RepoConfig]:
        return [repo_config(org=ORG, namespace=ns, org_readable=True) for ns in state["readable"]]

    async def _restricted(o: str) -> frozenset[str]:
        if state["restricted"] is None:
            raise ClassificationUnavailable("the directory could not be read")
        return frozenset(state["restricted"])

    monkeypatch.setattr(sharing, "tree", _tree)
    monkeypatch.setattr(repos, "config_entries", _entries)
    monkeypatch.setattr(namespace_classification, "restricted_set", _restricted)
    monkeypatch.setattr(sharing, "groups_of", _groups)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    monkeypatch.setattr(aliases, "verified_spellings", _spellings)
    monkeypatch.setattr("server.auth.directory.directory", lambda: state["directory"])
    return state


def _reads(audience: str) -> frozenset[str]:
    return asyncio.run(reach.audience_namespaces(ORG, reach.parse_audience(audience)))


def test_public_opens_the_collection_it_names_and_not_its_child(org: dict[str, Any]) -> None:
    org["grants"] = {PUBLIC: {"col-p": 1}}
    assert _reads("public") == {"col-p"}
    assert _reads("group:g") == {"col-p", "repo-open", "repo-open@release"}


def test_everyone_reaches_a_child_of_what_it_reads(org: dict[str, Any]) -> None:
    org["grants"] = {EVERYONE: {"col-p": 1}}
    assert {"col-p", "col-p-child"} <= _reads("everyone")
    assert "col-p" not in _reads("public")


def test_a_group_reads_its_own_grants_and_never_another_group_s(org: dict[str, Any]) -> None:
    org["grants"] = {"group:g": {"col-k": 1}, "group:h": {"col-p": 1}}
    assert "col-k" in _reads("group:g")
    assert "col-p" not in _reads("group:g")


def test_an_ordinary_namespace_never_qualifies_for_a_group(org: dict[str, Any]) -> None:
    org["grants"] = {"group:g": {"team-notes": 3, "col-k": 1}}
    assert "team-notes" not in _reads("group:g")
    assert "col-k" in _reads("group:g")


def test_a_person_reads_their_direct_grants_groups_and_open_repositories(
    org: dict[str, Any],
) -> None:
    org["grants"] = {"alice": {"team-notes": 1, "col-gone": 0}, "group:g": {"col-k": 1}}
    found = _reads("user:alice")
    assert {"team-notes", "col-k", "repo-open", "repo-open@release"} <= found
    assert "col-gone" not in found


def test_past_the_group_cap_no_group_grant_counts_for_a_person(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org["grants"] = {"group:g": {"col-k": 1}}
    org["groups"] = {"alice": ["group:g", "group:h"]}
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    assert "col-k" not in _reads("user:alice")
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 2)
    assert "col-k" in _reads("user:alice")


def test_an_inheriting_branch_is_read_with_its_trunk(org: dict[str, Any]) -> None:
    org["readable"] = []
    org["directory"] = _Directory({"repo-trunk": ("repo-trunk@release",)})
    org["grants"] = {"alice": {"repo-trunk": 1}}
    assert {"repo-trunk", "repo-trunk@release"} <= _reads("user:alice")
    assert "repo-trunk@release" not in _reads("group:g")


def test_an_org_readable_entry_its_directory_row_restricts_reaches_only_a_direct_grant(
    org: dict[str, Any],
) -> None:
    """The gate asks the directory row before the entry's flag, so no audience reads a
    repository the row restricts, nor its branches, but a person with a grant on it."""
    org["restricted"] = {"repo-open"}
    for audience in ("everyone", "group:g", "user:alice"):
        assert not {"repo-open", "repo-open@release"} & _reads(audience), audience
    org["grants"] = {"alice": {"repo-open": 1}}
    assert "repo-open" in _reads("user:alice")


def test_an_unreadable_directory_refuses_every_audience_that_reads_repositories(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each refusal carries its own reason, is retryable and is counted as `unreadable`,
    so neither a client nor an operator takes it for a store outage."""
    from server.observability import metrics

    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    org["restricted"] = None
    for audience in ("everyone", "group:g", "user:alice"):
        with pytest.raises(BackendUnavailableError) as refused:
            _reads(audience)
        detail = refused.value.to_detail()
        assert (detail["reason"], detail["retryable"]) == ("audience_directory_unread", True)
    assert ticks == ["unreadable"] * 3
    assert _reads("public") == set(), "public reads only a repository granted to it"


class _StoredGrants(_Directory):
    """The directory with the real `audience_granted`, over the stored grants."""

    audience_granted = IdentityDirectory.audience_granted


@pytest.mark.usefixtures("public_grants_on")
def test_unread_audience_grants_refuse_every_audience_as_an_unread_directory(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when grants that cannot be read refuse a narrowed read with a bare 503: the
    refusal carries the directory's reason, is retryable and is counted `unreadable`, as
    for the restricted set, `public` included."""
    from server.code.app import repo_audience
    from server.observability import metrics

    async def unread(o: str) -> Any:
        raise BackendUnavailableError("the repositories' audience grants could not be read")

    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    monkeypatch.setattr(repo_audience, "stored_rows", unread)
    org["directory"] = _StoredGrants({})
    for audience in ("everyone", "group:g", "user:alice", "public"):
        with pytest.raises(BackendUnavailableError) as refused:
            _reads(audience)
        detail = refused.value.to_detail()
        assert (detail["reason"], detail["retryable"]) == ("audience_directory_unread", True)
    assert ticks == ["unreadable"] * 4


def test_a_repository_is_read_under_the_audiences_its_grants_name(org: dict[str, Any]) -> None:
    org["directory"] = _Directory(
        {"repo-team": ("repo-team@release",)},
        {"group:g": {"repo-team"}, "public": {"repo-pub"}},
    )
    assert {"repo-open", "repo-team", "repo-team@release", "repo-pub"} <= _reads("group:g")
    assert "repo-team" not in _reads("group:h")
    assert _reads("public") == {"repo-pub"}
    # what anyone may read, the whole org may read too
    assert "repo-pub" in _reads("everyone") and "repo-team" not in _reads("everyone")
    # everyone is no audience grant: no repository's grants are read for it
    assert set(org["directory"].asked) == {
        ("group:g", "public"),
        ("group:h", "public"),
        ("public",),
    }


def test_a_person_reads_the_repositories_their_groups_and_public_are_granted(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person's audience reads less than a group of theirs does: a repository
    whose audience grants name their group, or `public`, is served to the group and must be
    served to each member alone."""
    org["readable"] = []
    org["directory"] = _Directory(
        {"repo-team": ("repo-team@release",)},
        {"group:g": {"repo-team"}, "group:h": {"repo-other"}, "public": {"repo-pub"}},
    )
    found = _reads("user:alice")
    assert {"repo-team", "repo-team@release", "repo-pub"} <= found
    assert "repo-other" not in found
    assert _reads("user:bob") >= {"repo-pub"} and "repo-team" not in _reads("user:bob")
    # past the group cap no group of theirs counts, and public still does
    org["groups"] = {"alice": ["group:g", "group:x"]}
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    capped = _reads("user:alice")
    assert "repo-pub" in capped and "repo-team" not in capped


def _asked(audience: str, names: list[str]) -> frozenset[str]:
    return asyncio.run(reach.audience_reads(ORG, names, reach.parse_audience(audience)))


@pytest.mark.parametrize("audience", ["public", "everyone", "group:g"])
def test_an_audience_asked_of_some_namespaces_answers_as_its_whole_reach(
    org: dict[str, Any], audience: str
) -> None:
    """Fails when `audience_reads` answers a namespace otherwise than the audience's whole
    reach does, or walks every trunk's branches to answer."""
    org["directory"] = _Directory(
        {"repo-open": ("repo-open@release",), "repo-team": ("repo-team@release",)},
        {"group:g": {"repo-team"}, "public": {"repo-pub"}},
    )
    org["grants"] = {PUBLIC: {"col-p": 1}, EVERYONE: {"col-k": 1}, "group:g": {"col-p": 1}}
    names = ["col-p", "col-p-child", "col-k", "repo-open", "repo-open@release", "team"]
    names += ["repo-team", "repo-team@release", "repo-pub"]
    asked = _asked(audience, names)
    assert org["directory"].walks == 0
    assert asked == frozenset(names) & _reads(audience)


def test_a_person_and_the_caller_alone_are_read_whole(org: dict[str, Any]) -> None:
    for audience in ("user:alice", ""):
        with pytest.raises(ValueError):
            _asked(audience, ["col-p"])


# ── resolve ───────────────────────────────────────────────────────────────


@pytest.fixture
def members(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"groups": {"group:g"}, "owners": {"bob": "bob"}, "fleet": True}

    async def _groups(o: str) -> set[str]:
        if isinstance(state["groups"], Exception):
            raise state["groups"]
        return state["groups"]

    async def _owner(o: str, name: str) -> str | None:
        return state["owners"].get(name)

    async def _canonical(o: str, subject: str) -> str:
        return subject.split("@")[0]

    async def _fleet(migration: int) -> bool:
        assert migration == reach.AUDIENCE_MIGRATION
        return bool(state["fleet"])

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(aliases, "canonical_subject", _canonical)
    monkeypatch.setattr(instances, "fleet_at_cached", _fleet)
    return state


def _resolve(
    field: str | None = None, header: str | None = None, *, content: bool = True, **token: Any
) -> reach.Reach:
    auth = principal("viewer", **token)
    return asyncio.run(
        reach.resolve(auth, ORG, field=field, header=header, content=content, pinned=False)
    )


def test_a_field_and_a_header_naming_two_audiences_conflict(members: dict[str, Any]) -> None:
    with pytest.raises(AudienceRequestError) as refused:
        _resolve("group:g", "everyone")
    assert refused.value.status_code == 400
    assert refused.value.extra["reason"] == "audience_conflict"
    assert _resolve("group:G", "group:g").audience.wire() == "group:g"


def test_a_bound_token_reads_only_for_its_audience(members: dict[str, Any]) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        _resolve("everyone", aud_principal="group:g")
    assert refused.value.extra["reason"] == "audience_bound"
    assert _resolve(aud_principal="group:g").audience.sent == "group:g"
    assert _resolve("group:g", aud_principal="group:g").narrowed


def test_an_unknown_group_and_an_unreadable_membership_answer_alike(
    members: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError) as unknown:
        _resolve("group:nobody")
    members["groups"] = RuntimeError("membership store down")
    with pytest.raises(ValidationError) as unread:
        _resolve("group:g")
    assert unknown.value.to_detail() == unread.value.to_detail()
    assert unknown.value.extra["reason"] == "audience_unresolved"


def test_a_person_audience_names_the_login_handle(members: dict[str, Any]) -> None:
    resolved = _resolve("user:bob", subject="bob@example.com", service_account=False)
    assert resolved.audience.wire() == "user:bob"
    assert resolved.person == "bob" and not resolved.narrowed
    with pytest.raises(ValidationError):
        _resolve("user:nobody")


@pytest.mark.parametrize("service_account", [True, False])
def test_only_a_request_that_reads_within_the_person_is_not_narrowed_by_them(
    members: dict[str, Any], service_account: bool
) -> None:
    """A delegation and a strict trusted caller acting for a person read within that
    person's live grants, so `user:<them>` narrows neither. A trusted caller acting for
    them by attribution reads under its own token's roles, so their audience narrows it
    as any other does. Each names the person, whatever the bot's token."""
    from server.auth.bot_flags import BotFlags

    person = {"subject": "bob@example.com", "service_account": False}
    delegated = _resolve("user:bob", act="sa:helper", **person)
    assert (delegated.mode, delegated.person, delegated.narrowed) == ("delegated", "bob", False)
    for flags, narrowed in [(BotFlags(acting_for="strict"), False), (BotFlags(), True)]:
        acting = _resolve(
            "user:bob",
            subject="bob@example.com",
            service_account=service_account,
            impersonated_by="sa:gateway",
            bot_flags=flags,
        )
        assert (acting.mode, acting.bot, acting.person) == (flags.acting_for, "gateway", "bob")
        assert acting.narrowed is narrowed
        assert _resolve(
            "group:g",
            subject="bob@example.com",
            service_account=service_account,
            impersonated_by="sa:gateway",
            bot_flags=flags,
        ).narrowed


def test_the_ledger_records_an_audience_once_every_process_reads_it(
    members: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user erasure of an earlier build matches a person audience under the one
    spelling it is given, so a reach records its audience only once the fleet runs the
    audience gate."""
    from server.observability import ledger

    monkeypatch.setattr(bot_flags, "for_subject", AsyncMock(return_value=bot_flags.NO_FLAGS))
    for fleet in (False, True):
        members["fleet"] = fleet
        resolved = _resolve("user:bob", subject="ann", service_account=False, act="sa:helper")
        assert resolved.recorded is fleet
        with reach.bound(resolved):
            turn = ledger.turn_identity()
        assert (turn.bot, turn.audience) == ("helper", "user:bob" if fleet else "")


def test_an_op_that_answers_no_content_reads_for_the_caller(members: dict[str, Any]) -> None:
    assert _resolve("group:nobody", content=False).audience is reach.SELF
    assert _resolve().audience is reach.SELF


def _pinned(subject: str, *, service_account: bool = False, **fields: Any) -> Any:
    """A token of `subject` pinned to one user's rows (`read_user_id`)."""
    return principal(
        "viewer",
        subject=subject,
        service_account=service_account,
        read_scope="own_user",
        read_user_id="u1",
        **fields,
    )


def _resolve_pinned(auth: Any, audience: str) -> reach.Reach:
    return asyncio.run(
        reach.resolve(auth, ORG, field=audience, header=None, content=True, pinned=True)
    )


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="own"),
        pytest.param(
            {"impersonated_by": "sa:helper", "bot_flags": BotFlags(acting_for="strict")},
            id="strict",
        ),
        pytest.param({"act": "sa:helper", "delegation_id": "d-1"}, id="delegated"),
    ],
)
def test_a_pinned_token_that_reads_as_a_person_is_served_under_that_person_alone(
    members: dict[str, Any], fields: dict[str, Any]
) -> None:
    """Fails when a pinned token that reads as bob, by its own token, acting strictly for
    him or by his delegation, is refused `user:bob` or served `user:alice`, who exists, or
    when the refusal does not name the audience it is served under."""
    members["owners"]["alice"] = "alice"
    auth = _pinned("bob", **fields)

    served = _resolve_pinned(auth, "User:Bob")
    assert served.audience.wire() == "user:bob" and not served.narrowed

    with pytest.raises(AuthInsufficientError) as refused:
        _resolve_pinned(auth, "user:alice")
    assert refused.value.extra["reason"] == "audience_user_rows"
    assert str(refused.value) == (
        "an audience-scoped read serves shared rows only, and this token reads one user's "
        "rows: send it without an audience, or with user:<the person this token reads as>, "
        "spelled as the request names that person (the token's subject, or "
        "X-Loom-On-Behalf-Of)"
    )


@pytest.mark.parametrize(
    "auth",
    [
        pytest.param(_pinned("user:u1", impersonated_by="gateway"), id="end_user"),
        pytest.param(_pinned("sa:reporter", service_account=True), id="service_account"),
        pytest.param(_pinned("bob", impersonated_by="sa:helper"), id="attribution"),
    ],
)
def test_a_pinned_token_that_reads_as_no_person_is_refused_every_audience(
    members: dict[str, Any], auth: Any
) -> None:
    """Fails when a pinned token that reads as no person (an end user's, a service
    account's, a trusted bot's acting for bob by attribution) is served an audience, even
    `user:bob` for the bot that acts for him, or is told to send one."""
    for audience in ("user:bob", "user:u1", "group:g", "everyone"):
        with pytest.raises(AuthInsufficientError) as refused:
            _resolve_pinned(auth, audience)
        assert refused.value.extra["reason"] == "audience_user_rows", audience
        assert str(refused.value) == (
            "an audience-scoped read serves shared rows only, and this token reads one "
            "user's rows as no person: send it without an audience"
        )


def test_the_op_gate_counts_a_bound_token_s_refusal_and_not_a_pinned_one_s(
    monkeypatch: pytest.MonkeyPatch, members: dict[str, Any]
) -> None:
    """Fails when the op gate counts a pinned token's `audience_user_rows` in
    `loom.auth.refusals`, which `read_scope` does not count for the same reason, or no
    longer counts a bound token's `audience_bound`."""
    from server.observability.metrics import auth_refusal_reason
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    counted: list[str] = []
    monkeypatch.setattr(
        gates, "record_auth_refusal", lambda e, **_: counted.append(auth_refusal_reason(e))
    )
    op = OPERATIONS_BY_NAME["search.query"]
    payload = SimpleNamespace(org=ORG, audience="everyone")
    pinned = principal("viewer", read_scope="own_user", read_user_id="u1")
    bound = principal("viewer", aud_principal="group:g")
    for caller, reason in ((pinned, "audience_user_rows"), (bound, "audience_bound")):
        with pytest.raises(AuthInsufficientError) as refused:
            asyncio.run(gates.audience(op, caller, payload, None, transport="http"))
        assert refused.value.extra["reason"] == reason
    assert counted == ["audience_bound"]


@pytest.mark.parametrize("audience", ["group:g", "group:nobody", "user:bob", "user:nobody"])
def test_a_token_of_another_org_learns_nothing_of_its_groups_or_people(
    monkeypatch: pytest.MonkeyPatch, members: dict[str, Any], audience: str
) -> None:
    """The op gate reads no group or person of an org the token may not act in: it
    reads for the caller alone, whether the name exists there or not, and the
    authorization that follows refuses the org. A token of the org reads them."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    reads: list[str] = []

    async def _groups(o: str) -> set[str]:
        reads.append(o)
        return {"group:g"}

    async def _owner(o: str, name: str) -> str | None:
        reads.append(o)
        return "bob" if name == "bob" else None

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(bot_flags, "for_subject", AsyncMock(return_value=bot_flags.NO_FLAGS))
    payload = SimpleNamespace(org=ORG, audience=audience)

    def _audience(org: str) -> reach.Reach:
        caller = principal("viewer", org=org)
        op = OPERATIONS_BY_NAME["search.query"]
        resolved, _ = asyncio.run(gates.audience(op, caller, payload, None, transport="http"))
        return resolved

    resolved = _audience("other")
    assert resolved.audience is reach.SELF and resolved.org == ORG and not reads
    try:
        _audience(ORG)
    except ValidationError:
        pass
    assert reads == [ORG]


# ── the withheld state ────────────────────────────────────────────────────


def _group() -> reach.Reach:
    return reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


def test_a_note_makes_the_request_s_cut_true() -> None:
    assert not reach.audience_cut()
    with reach.bound(_group()):
        assert not reach.audience_cut()
        reach.note_withheld("col-k")
        assert reach.audience_cut() and reach.withheld_namespaces() == {"col-k"}
    with reach.bound(_group()):
        reach.note_unlisted()
        assert reach.audience_cut() and not reach.withheld_namespaces()
    assert reach.current() is None and not reach.audience_cut()


def test_two_requests_never_share_a_cut_and_a_request_s_tasks_do() -> None:
    async def request(note: bool) -> bool:
        with reach.bound(_group()):

            async def child() -> None:
                if note:
                    reach.note_withheld("col-k")

            await asyncio.gather(child(), asyncio.sleep(0))
            await asyncio.sleep(0)
            return reach.audience_cut()

    async def both() -> list[bool]:
        return list(await asyncio.gather(request(True), request(False)))

    assert asyncio.run(both()) == [True, False]


def test_a_held_cut_stays_in_its_block_and_one_noted_apart_stays_apart() -> None:
    """A cut noted inside `withheld_held` goes into the dict it yields and not to the
    request; one noted inside a `noted_apart` block within it stays in that block alone.
    Fails when `noted_apart` leaves the enclosing hold in force, so a count that serves the
    request nothing adds its cuts to a check's held ones."""
    with reach.bound(_group()):
        with reach.withheld_held() as held:
            reach.note_withheld("col-held")
            with reach.noted_apart():
                reach.note_withheld("col-apart")
                assert reach.withheld_namespaces() == {"col-apart"}
            assert held == {"col-held": "audience"}
        assert not reach.audience_cut()
        reach.note_withheld("col-k")
        assert reach.withheld_namespaces() == {"col-k"}


def test_a_seen_cut_is_noted_for_the_request_too_and_another_request_takes_it() -> None:
    """A cut noted inside `cuts_seen` is noted for the request, so what the block decides
    from it stands, and kept in the `Cuts` it yields, which `note_cuts` notes for another
    request; a cut a `withheld_held` or `noted_apart` block keeps is not the request's and
    is not seen, by a block opened inside `noted_apart` too. A block inside another, as a
    label scope's build inside a shared read, passes what it saw to the outer one. Fails
    when a shared read's cuts reach only the request it ran under, or when one a block
    kept to itself reaches another request."""
    with reach.bound(_group()), reach.cuts_seen() as seen:
        with reach.cuts_seen() as inner:
            reach.note_withheld("col-a", "labelled_namespace")
        assert inner.withheld == {"col-a": "labelled_namespace"} and not inner.unlisted
        with reach.withheld_held():
            reach.note_withheld("col-held")
        with reach.noted_apart():
            reach.note_withheld("col-apart")
            reach.note_unlisted()
            # A block opened inside one apart sees none of its cuts either.
            with reach.cuts_seen() as apart:
                reach.note_withheld("col-apart-seen")
                reach.note_unlisted()
            assert reach.in_noted_apart() and (apart.withheld, apart.unlisted) == ({}, False)
        assert not reach.in_noted_apart()
        assert reach.withheld_namespaces() == {"col-a"} and not seen.unlisted
        reach.note_unlisted()
    assert (seen.withheld, seen.unlisted) == ({"col-a": "labelled_namespace"}, True)
    with reach.bound(_group()):
        reach.note_cuts(seen)
        assert reach.withheld_counts() == {"labelled_namespace": 1}
        assert reach.withheld_namespaces("labelled_namespace") == {"col-a"}
    # An unnamed cut alone is a cut too.
    with reach.bound(_group()):
        assert not reach.audience_cut()
        reach.note_cuts(reach.Cuts(unlisted=True))
        assert reach.audience_cut() and reach.withheld_namespaces() == frozenset()


def _ticks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.observability import metrics

    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    return ticks


def _read_in(reached: reach.Reach, *, metered: bool) -> None:
    """The bound block's shared read of its audience's namespaces, in a task of its own
    (`audience_namespaces`), whose refusal is swallowed here."""

    async def request() -> None:
        with reach.bound(reached, metered=metered):
            try:
                await reach.audience_namespaces(ORG, reached.audience)
            except BackendUnavailableError:
                pass

    asyncio.run(request())


def test_an_unmetered_block_ticks_no_unreadable_directory(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the server's own read under an audience (`metered=False`) ticks
    `unreadable` for a directory it could not read: the shared read runs in a task whose
    context is copied as it starts."""
    ticks = _ticks(monkeypatch)
    org["restricted"] = None
    _read_in(_group(), metered=False)
    assert ticks == []
    _read_in(_group(), metered=True)
    assert ticks == ["unreadable"]


def test_an_unmetered_block_ticks_no_groups_capped(
    org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the server's own read for a person past the group cap ticks
    `groups_capped`."""
    ticks = _ticks(monkeypatch)
    org["groups"] = {"alice": ["group:g", "group:h"]}
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    alice = reach.Reach(org=ORG, audience=reach.parse_audience("user:alice"))
    _read_in(alice, metered=False)
    assert ticks == []
    _read_in(alice, metered=True)
    assert ticks == ["groups_capped"]


def test_a_block_bound_inside_an_unmetered_one_is_unmetered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block bound inside the server's own read, metered by default, ticks
    `loom.read.audience`, or when the unmetered block leaves the request it ran in
    unmetered."""
    ticks = _ticks(monkeypatch)
    with reach.bound(_group(), metered=False):
        with reach.bound(_group()):
            reach.note_withheld("col-k")
        reach.note_withheld("col-k")
    assert ticks == []
    with reach.bound(_group()):
        with reach.bound(_group(), metered=False):
            pass
        reach.note_withheld("col-k")
    assert ticks == ["withheld"]


def test_a_shared_read_s_failure_is_retrieved_once_its_awaiter_was_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request's audience read runs on when its only awaiter is cancelled; when it
    then fails, the loop has no unretrieved failure to report."""
    import gc

    release = asyncio.Event()
    reported: list[dict[str, Any]] = []

    async def _namespaces(org: str, audience: reach.Audience) -> frozenset[str]:
        await release.wait()
        raise RuntimeError("grant maps down")

    monkeypatch.setattr(reach, "_namespaces", _namespaces)

    async def request() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: reported.append(context)
        )
        group = _group()
        with reach.bound(group):
            waiter = asyncio.ensure_future(reach.audience_namespaces(ORG, group.audience))
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        release.set()
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(request())
    gc.collect()
    assert reported == []


def test_a_request_names_each_spelling_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every check of a request that asks reads one login handle per spelling; another
    request, another org and no request read again, and a failed read raises each time
    it is asked."""
    asked: list[tuple[str, str]] = []

    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        asked.append((org, subject))
        await asyncio.sleep(0)
        if subject == "down@example.com":
            raise ConnectionError("directory")
        return "alice"

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    email = "alice@example.com"

    async def requests() -> None:
        with reach.bound(reach.Reach(org=ORG)):
            both = await asyncio.gather(
                reach.login_handle(ORG, email), reach.login_handle(ORG, email)
            )
            assert both == ["alice", "alice"] and await reach.login_handle(ORG, email) == "alice"
            await reach.login_handle("other", email)
            for _ in range(2):
                with pytest.raises(ConnectionError):
                    await reach.login_handle(ORG, "down@example.com")
        with reach.bound(reach.Reach(org=ORG)):
            await reach.login_handle(ORG, email)
        await reach.login_handle(ORG, email)

    asyncio.run(requests())
    assert asked == [
        (ORG, email),
        ("other", email),
        (ORG, "down@example.com"),
        (ORG, email),
        (ORG, email),
    ]


def test_a_login_handle_read_apart_stays_in_its_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `login_handles_apart` block takes the handles the request read, and what it reads,
    a failed read included, stays in it: the request reads that spelling again once the
    block ends. A `noted_apart` block inside takes the block's copy and reads apart from
    it."""
    asked: list[str] = []
    up = False

    async def canonical_subject(_org: str, subject: str, **kw: Any) -> str:
        asked.append(subject)
        if not up:
            raise ConnectionError("directory")
        return subject

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)

    async def request() -> None:
        nonlocal up
        with reach.bound(reach.Reach(org=ORG)):
            up = True
            await reach.login_handle(ORG, "kept")
            up = False
            with reach.login_handles_apart():
                assert await reach.login_handle(ORG, "kept") == "kept"
                with pytest.raises(ConnectionError):
                    await reach.login_handle(ORG, "down")
                up = True
                with reach.noted_apart(reads_apart=True):
                    with pytest.raises(ConnectionError):
                        await reach.login_handle(ORG, "down")
                    assert await reach.login_handle(ORG, "inner") == "inner"
                up = False
                with pytest.raises(ConnectionError):
                    await reach.login_handle(ORG, "down")
                with pytest.raises(ConnectionError):
                    await reach.login_handle(ORG, "inner")
            up = True
            assert await reach.login_handle(ORG, "down") == "down"

    asyncio.run(request())
    assert asked == ["kept", "down", "inner", "inner", "down"]
