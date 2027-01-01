"""`copy_rule_standing.standing`, `copy_rule_standing.owner_standing` and
`authz.claims_reach`: whether a copy rule's owner still reaches both namespaces, and each
namespace the default label of either names, with no token, decided from the directory,
the revocation list and the owner's grants by the law a request takes. Then
`copy_rule_standing.owner_scope` and `namespace_labels.principal_scope`: what the owner
reads of the source under the claims her standing was read by, a lapsed removal held only
where the gate admits her now.

The directory, the alias read, the revocation cutoffs and the provisioning check are
stand-ins; the grant decision is the real `authz.claims_reach` over a recording client
that answers the grant read from the grants a test gives the owner. The label scope's
removals and label settings are stand-ins, and the gate's check under them is the real
one.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import aliases, authz, fail_closed, login, namespace_labels, revocation, scim
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthorizationClaims
from server.core import grant_cache
from server.core.errors import BackendUnavailableError, IdentityIncompleteError
from server.core.label_scope import LabelScope, Primitives, Removal
from server.memory.app import copy_rule_standing
from server.memory.app.copy_rule_standing import standing
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG, OWNER, EMAIL, SOURCE, TEAM = "acme", "alice", "alice@example.com", "notes", "team"
# The alias read the fixture replaces: one case runs it over the accounts it gives.
_VERIFIED_SPELLINGS = aliases.verified_spellings
# The consent, to the microsecond as a save stores it, and its unix second.
CONSENT, ISSUED = datetime(2031, 5, 7, 12, 0, 0, 250_000), 1935921600


class _Directory:
    def __init__(self, world: Any) -> None:
        self.world = world

    async def is_restricted(self, org: str, namespace: str) -> bool:
        assert org == ORG
        self.world.asked.append(namespace)
        if self.world.directory_down:
            raise ClassificationUnavailable("the restricted set could not be read")
        return namespace in self.world.restricted

    def code_entry(self, org: str, namespace: str) -> None:
        return None

    async def is_repository(self, org: str, namespace: str, **_: bool) -> bool:
        return False

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""  # no branch takes a trunk's readers

    def inheriting_branches(self, org: str, trunks: Any) -> dict[str, tuple[str, ...]]:
        return {}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A deployment with sign-in on where `alice`, also known by her verified email,
    holds `grants` (namespace to role, each stored under `granted_as`). `ch.calls` holds
    every statement, `asked` each namespace the directory was asked about, and `claims`
    the claims each provisioning check got."""
    state = SimpleNamespace(
        grants={SOURCE: "viewer", TEAM: "writer"},
        granted_as=OWNER,
        spellings=[OWNER, EMAIL],
        cutoffs={},
        revoked_in=[],
        deactivated=False,
        restricted=set(),
        directory_down=False,
        grants_down=False,
        asked=[],
        claims=[],
        ch=RecordingCH(strict=False),
    )

    def grant_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if state.grants_down:
            raise ConnectionError("the grant read failed")
        held = state.granted_as in params["subs"] and params["ns"] in state.grants
        return [{"role": state.grants[params["ns"]]}] if held else []

    state.ch.on("FROM loom.namespace_grants", grant_rows)
    state.ch.install(monkeypatch)

    async def verified_spellings(org: str, subject: str) -> list[str]:
        assert (org, subject) == (ORG, OWNER)
        return list(state.spellings)

    async def read_aliases(org: str, subject: str, ch: Any) -> list[str]:
        assert (org, subject) == (ORG, OWNER)
        return list(state.spellings)

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        state.revoked_in.append(org)
        return {s: c for s, c in state.cutoffs.items() if s in subjects}

    async def refuses_auth(auth: AuthorizationClaims, *, org: str | None = None) -> bool:
        state.claims.append(auth)
        return state.deactivated

    async def held(org: str | None, auth: Any) -> None:
        return None

    directory = _Directory(state)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(copy_rule_standing, "directory", lambda: directory)
    monkeypatch.setattr(authz, "directory", lambda: directory)
    monkeypatch.setattr(aliases, "verified_spellings", verified_spellings)
    monkeypatch.setattr(aliases, "read_aliases", read_aliases)
    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    monkeypatch.setattr(scim, "refuses_auth", refuses_auth)
    monkeypatch.setattr("server.auth.tenancy.ensure_held", held)
    # The spellings the gate keeps for a subject start and end empty.
    aliases.invalidate_org(ORG)
    yield state
    aliases.invalidate_org(ORG)


async def answer(**over: Any) -> str:
    args = {"org": ORG, "owner": OWNER, "source": SOURCE, "destination": TEAM, **over}
    return await standing(consented_at=CONSENT, **args)


def grant_reads(world: Any) -> list[str]:
    """The namespace of each grant read made, in order."""
    return [s.params["ns"] for s in world.ch.statements("FROM loom.namespace_grants")]


async def test_the_claims_carry_no_namespace_no_role_and_the_consent_time(world: Any) -> None:
    assert await answer() == "ok"
    assert world.claims and all(
        claims
        == AuthorizationClaims(
            subject=OWNER,
            org=ORG,
            namespaces=(),
            roles=(),
            is_service_account=False,
            issued_at=ISSUED,
        )
        for claims in world.claims
    )
    assert grant_reads(world) == [SOURCE, TEAM]


async def test_a_grant_under_another_verified_spelling_admits(world: Any) -> None:
    world.granted_as = EMAIL
    assert await answer() == "ok"
    # A spelling the directory no longer ties to the owner holds nothing of hers, though
    # the gate's own read of her spellings was kept a moment ago.
    world.spellings = [OWNER]
    assert await aliases.subject_aliases(ORG, OWNER) == [OWNER, EMAIL]
    assert await answer() == "owner_lost_access"
    # And a spelling tied since that read admits at once.
    world.spellings = [OWNER, EMAIL]
    assert await aliases.subject_aliases(ORG, OWNER) == [OWNER]
    assert await answer() == "ok"


async def test_a_revocation_of_an_unverified_spelling_reaches_the_owner(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revocation is written under every spelling of its subject, an unverified email
    and an email's lower case included (`aliases.spellings`), so the read by the owner's
    verified spellings finds the row of her handle."""

    async def rows(
        org: str,
        subject: str,
        ch: Any,
        *,
        verified: bool = True,
        conn: Any = None,
        with_aliases: bool = False,
        whole: bool = False,
    ) -> list[Any]:
        return [] if verified else [{"owner_email": OWNER, "contact_email": "al@example.com"}]

    monkeypatch.setattr(aliases, "_rows", rows)
    world.spellings = [OWNER]
    written = await aliases.spellings(ORG, "Al@Example.com")
    assert written == ["Al@Example.com", "al@example.com", OWNER]
    world.cutoffs = dict.fromkeys(written)
    assert await answer() == "owner_revoked"


@pytest.mark.parametrize("restricted", [SOURCE, TEAM])
async def test_restricted_is_decided_before_any_grant_is_read(world: Any, restricted: str) -> None:
    world.restricted = {restricted}
    world.grants = {}
    assert await answer() == "restricted"
    assert grant_reads(world) == [] and world.claims == []
    assert world.ch.calls == []
    # The same owner on standard namespaces is decided by her grants.
    world.restricted = set()
    assert await answer() == "owner_lost_access"
    assert grant_reads(world) == [SOURCE]


async def test_an_unreadable_directory_is_unverified_not_restricted(world: Any) -> None:
    world.directory_down = True
    assert await answer() == "unverified"
    assert world.asked == [SOURCE] and world.ch.calls == []
    world.directory_down = False
    assert await answer() == "ok"


async def test_a_revocation_after_the_consent_is_owner_revoked(world: Any) -> None:
    for subject in (OWNER, EMAIL):
        for cutoff in (None, ISSUED + 1):
            world.cutoffs = {subject: cutoff}
            assert await answer() == "owner_revoked", (subject, cutoff)
    assert grant_reads(world) == []
    # A cutoff at or before the consent leaves an owner who signed in again since, and a
    # revocation of somebody else is not hers.
    for cutoffs in ({OWNER: ISSUED}, {EMAIL: ISSUED - 3600}, {"bob": None}):
        world.cutoffs = cutoffs
        assert await answer() == "ok", cutoffs


async def test_the_owners_revocations_are_read_in_the_rules_org(world: Any) -> None:
    """The org's own SCIM revocation of the owner counts as her own row there."""
    assert await answer() == "ok"
    assert world.revoked_in == [ORG]


async def test_a_deactivated_owner_is_owner_revoked(world: Any) -> None:
    world.deactivated = True
    assert await answer() == "owner_revoked"
    assert grant_reads(world) == [] and len(world.claims) == 1
    world.deactivated = False
    assert await answer() == "ok"


async def test_an_unread_grant_map_is_unverified_not_lost_access(world: Any) -> None:
    world.grants_down = True
    assert await answer() == "unverified"
    world.grants_down = False
    world.grants = {}
    assert await answer() == "owner_lost_access"


@pytest.mark.parametrize(
    "failure",
    [
        login.SignInUnavailable("the directory could not be read"),
        BackendUnavailableError("the provisioning state could not be read"),
        # A server error the client raises as the driver gave it.
        DatabaseError("Code: 60. Unknown table expression identifier"),
    ],
)
async def test_a_failed_read_is_unverified_and_names_no_cause(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    async def down(*args: Any, **kw: Any) -> Any:
        raise failure

    for module, name in (
        (aliases, "verified_spellings"),
        (revocation, "cutoffs"),
        (authz, "check_acted_for"),
        (authz, "claims_reach"),
    ):
        with monkeypatch.context() as patch, caplog.at_level("WARNING"):
            caplog.clear()
            patch.setattr(module, name, down)
            assert await answer() == "unverified", name
            assert type(failure).__name__ in caplog.text and str(failure) not in caplog.text
    assert await answer() == "ok"


@pytest.mark.parametrize(
    ("others", "expected"),
    [(aliases.TIE_ROWS - 2, "owner_revoked"), (aliases.TIE_ROWS, "unverified")],
    ids=["every account read", "a read at its bound"],
)
async def test_a_read_that_may_leave_an_account_out_is_unverified(
    world: Any, monkeypatch: pytest.MonkeyPatch, others: int, expected: str
) -> None:
    """Fails when the owner's standing is decided from a tie read that returned its
    bound of accounts. The owner's email was cut off after the consent, and the
    revocations are read under the spellings the read returns: the statement takes any
    `TIE_ROWS` of the accounts that name the owner, here leaving out the owner's own,
    which holds the email. A read of fewer accounts returns it and decides."""
    own = {"owner_email": OWNER, "contact_email": EMAIL}
    named = [{"owner_email": f"handle-{i}", "contact_email": OWNER} for i in range(others)]

    async def stored(org: str, subject: str, ch: Any, **_kw: Any) -> list[dict[str, Any]]:
        assert (org, subject) == (ORG, OWNER)
        return [*named, own][: aliases.TIE_ROWS]

    monkeypatch.setattr(aliases, "verified_spellings", _VERIFIED_SPELLINGS)
    monkeypatch.setattr(aliases, "_rows_in_clickhouse", stored)
    world.cutoffs = {EMAIL: ISSUED + 1}
    assert await answer() == expected


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        ({SOURCE: "viewer", TEAM: "viewer"}, "owner_lost_access"),
        ({SOURCE: "viewer", TEAM: "writer"}, "ok"),
        ({SOURCE: "admin", TEAM: "admin"}, "ok"),
        ({TEAM: "writer"}, "owner_lost_access"),
        ({SOURCE: "viewer"}, "owner_lost_access"),
    ],
)
async def test_viewer_on_the_destination_is_not_enough(
    world: Any, grants: dict[str, str], expected: str
) -> None:
    world.grants = grants
    assert await answer() == expected


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        ({SOURCE: "viewer", TEAM: "writer"}, "owner_lost_access"),
        ({SOURCE: "viewer", TEAM: "writer", "finance": "viewer"}, "ok"),
    ],
    ids=["label_not_read", "label_read"],
)
async def test_an_owner_who_does_not_read_the_sources_default_label_lost_access(
    world: Any, monkeypatch: pytest.MonkeyPatch, grants: dict[str, str], expected: str
) -> None:
    """The gate admits a reader to a namespace with a default label only when it reads every
    namespace the label names. A run with nobody present reads the source as its owner
    would: an owner with no grant on `finance`, which the source's default label names,
    does not read the source. Fails when standing takes the grant on the source alone."""

    async def default_label(org: str, namespace: str) -> frozenset[str]:
        return frozenset({"finance"}) if namespace == SOURCE else frozenset()

    monkeypatch.setattr(namespace_labels, "default_label", default_label)
    world.grants = grants
    assert await answer() == expected


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        ({SOURCE: "viewer", TEAM: "writer"}, "owner_lost_access"),
        ({SOURCE: "viewer", TEAM: "writer", "finance": "viewer"}, "ok"),
    ],
    ids=["label_not_read", "label_read"],
)
async def test_an_owner_who_does_not_read_the_destinations_default_label_lost_access(
    world: Any, monkeypatch: pytest.MonkeyPatch, grants: dict[str, str], expected: str
) -> None:
    """The gate takes the label step on every role's check, a write's included: an owner
    with no grant on `finance`, which the destination's default label names, is not
    admitted to write there signed in, so no run writes there for her. Fails when
    standing takes the destination's grant alone."""

    async def default_label(org: str, namespace: str) -> frozenset[str]:
        return frozenset({"finance"}) if namespace == TEAM else frozenset()

    monkeypatch.setattr(namespace_labels, "default_label", default_label)
    world.grants = grants
    assert await answer() == expected
    assert grant_reads(world) == [SOURCE, TEAM, "finance"]


@pytest.mark.parametrize("labelled", [SOURCE, TEAM])
async def test_a_restricted_namespace_a_default_label_names_is_restricted(
    world: Any, monkeypatch: pytest.MonkeyPatch, labelled: str
) -> None:
    """A namespace a default label names opens, when restricted, only to a token that
    names it, which a run with nobody present has not: the rule is `restricted` before any
    grant is read, as for a restricted source. Fails when it answers by the grants."""

    async def default_label(org: str, namespace: str) -> frozenset[str]:
        return frozenset({"vault"}) if namespace == labelled else frozenset()

    monkeypatch.setattr(namespace_labels, "default_label", default_label)
    world.grants = {SOURCE: "viewer", TEAM: "writer", "vault": "viewer"}
    world.restricted = {"vault"}
    assert await answer() == "restricted"
    assert (world.asked, grant_reads(world), world.claims) == ([SOURCE, TEAM, "vault"], [], [])


async def test_sign_in_off_is_unverified(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await answer() == "unverified"
    # Decided first: nothing is asked of the directory or the store.
    assert world.asked == [] and world.ch.calls == [] and world.claims == []


async def test_claims_reach_answers_true_false_and_none(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = AuthorizationClaims(
        subject=OWNER, org=ORG, namespaces=(), roles=(), is_service_account=False
    )
    assert await authz.claims_reach(owner, ORG, SOURCE) is True
    assert await authz.claims_reach(owner, ORG, TEAM, Role.WRITER) is True
    assert await authz.claims_reach(owner, ORG, SOURCE, Role.WRITER) is False
    assert await authz.claims_reach(owner, ORG, "elsewhere") is False
    assert await authz.claims_reach(owner, "another-org", SOURCE) is False
    # A refusal after a read it needed failed is None, and the next call starts clean.
    world.grants_down = True
    assert await authz.claims_reach(owner, ORG, SOURCE) is None
    world.grants_down = False
    assert await authz.claims_reach(owner, ORG, SOURCE) is True
    assert await authz.claims_reach(owner, ORG, SOURCE, Role.ADMIN) is False

    async def refuse(error: Exception) -> bool | None:
        async def check(*args: Any, **kw: Any) -> None:
            fail_closed.note_unreadable() if isinstance(error, PermissionError) else None
            raise error

        monkeypatch.setattr(authz, "_check_claims", fail_closed.marks_unverified(check))
        return await authz.claims_reach(owner, ORG, SOURCE)

    assert await refuse(PermissionError("refused after an unread grant")) is None
    assert await refuse(IdentityIncompleteError("no namespace named")) is False
    # Any other error is the caller's to handle.
    with pytest.raises(BackendUnavailableError):
        await refuse(BackendUnavailableError("the grants could not be read"))


async def test_one_check_makes_a_fixed_number_of_reads(world: Any) -> None:
    """Stress: the statements of one check do not grow with the owner's grants."""

    async def statements(count: int) -> int:
        world.grants = {f"namespace-{n:03d}": "writer" for n in range(count - 2)}
        world.grants.update({SOURCE: "viewer", TEAM: "writer"})
        world.ch.calls.clear()
        assert await answer() == "ok"
        return len(world.ch.calls)

    few, many = await statements(2), await statements(500)
    assert few == many, (few, many)
    assert grant_reads(world) == [SOURCE, TEAM]


# A removal on the source whose rule no longer holds: the source's default label does not
# name `r9`, so a reader holds the entry only where the gate admits it to `r9` now.
LAPSED = Removal(SOURCE, "r9", 0, "default_label")


@pytest.fixture
def removals(world: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The org holds one removal, `LAPSED`, and stores the default label of each namespace
    in `label_settings`. The removal and settings reads and the lapse facts are stand-ins;
    the label state built from them, the gate's check and the grant read under it are the
    real ones."""
    world.label_settings = {}

    async def load(org: str) -> tuple[Removal, ...]:
        return (LAPSED,)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives()

    async def label_state(org: str) -> Any:
        rows = [{"namespace": n, "default_label": k} for n, k in world.label_settings.items()]
        return namespace_labels._state_of(rows)

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", label_state)
    monkeypatch.setattr(namespace_labels, "_unread_at", {})
    monkeypatch.setattr(namespace_labels, "_load_removals", load)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    yield world
    grant_cache.clear()


async def owner_reads(world: Any) -> LabelScope | None:
    """What the owner reads of the source by its removals, under the claims her standing
    read her grants by, as a run with nobody present reads it."""
    verdict, claims = await copy_rule_standing.owner_standing(ORG, OWNER, SOURCE, TEAM, CONSENT)
    assert verdict == "ok"
    return await copy_rule_standing.owner_scope(ORG, SOURCE, claims)


@pytest.mark.parametrize(
    ("grants", "settings", "held"),
    [
        ({"r9": "viewer"}, {}, True),
        ({}, {}, False),
        ({"r9": "viewer"}, {"r9": ("vault",)}, False),
        ({"r9": "viewer", "vault": "viewer"}, {"r9": ("vault",)}, True),
    ],
    ids=["viewer_on_r9", "no_grant", "r9_label_not_held", "r9_label_held"],
)
async def test_the_owner_holds_a_lapsed_entry_only_where_the_gate_admits_her_now(
    removals: Any, grants: dict[str, str], settings: dict[str, Any], held: bool
) -> None:
    """The run reads the source as the gate admits the owner now, through her own grant
    read and the label step of the removed namespace: viewer on `r9` holds the entry, no
    grant leaves it unheld, and so does a default label of `r9` that names a namespace
    she does not read. Fails when the owner's scope holds an entry the gate refuses her."""
    removals.grants = {SOURCE: "viewer", TEAM: "writer", **grants}
    removals.label_settings = settings
    scope = await owner_reads(removals)
    assert scope is not None and not scope.removals_unverified
    assert dict(scope.unheld) == ({} if held else {SOURCE: (LAPSED.entry,)})
    assert "r9" in grant_reads(removals)


async def test_a_failed_grant_read_leaves_the_owners_scope_unverified(removals: Any) -> None:
    """The gate's check of `r9` could not read the owner's grant: the entry is unheld and
    the scope says it is unverified, so the run fails rather than reading fewer rows.
    Fails when an unread grant reads as a refusal."""
    removals.grants = {SOURCE: "viewer", TEAM: "writer", "r9": "viewer"}
    verdict, claims = await copy_rule_standing.owner_standing(ORG, OWNER, SOURCE, TEAM, CONSENT)
    assert verdict == "ok"
    removals.grants_down = True
    scope = await copy_rule_standing.owner_scope(ORG, SOURCE, claims)
    assert scope is not None and scope.removals_unverified
    assert dict(scope.unheld) == {SOURCE: (LAPSED.entry,)}
