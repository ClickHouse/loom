"""`person.remove`: an org admin removes a person from its own org in one call.

Each step is faked at the helper it calls, so the tests read the order the steps run in,
what is refused before any of them, and what the answer and the audit row carry. The
stores behind each helper are their own tests' (`test_admin_revoke_subject.py`,
`test_scim.py`, the erasure suites); the integration test runs the whole call in both
storage modes (`tests/integration/test_person_remove.py`)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import aliases, subject_revocation
from server.auth.context import set_current_auth
from server.auth.jwt import mint_token, verify_token
from server.core import org_admins
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.api.erasure import MemoriesWrittenLeft
from server.erasure.app import handlers as erasure
from server.erasure.app import namespace_purge
from server.identity.api.models_person import PersonRemoveInput
from server.identity.app import grants, org_admin_changes, person_remove
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

# The rows owned under the person's spellings: their account (named after them), the
# namespace Loom provisioned for them, the one single sign-on gave them, and a shared one
# they registered, which stays the org's.
_OWNED = [
    ("kim", "kim"),
    ("personal-kim", "kim"),
    ("u-kim-3f2a9c1d", "kim@acme.example"),
    ("team-docs", "kim"),
]
_OWN = ["kim", "personal-kim", "u-kim-3f2a9c1d"]


class _Steps:
    """Every helper `person.remove` calls, each recording its call in `calls`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.last_admin = False  # the person is the org's last org admin
        self.org_admin = True  # the person holds an org admin row
        self.hidden: set[str] = set()  # own namespaces the caller's org-wide read hides
        self.left = [
            MemoriesWrittenLeft(namespace="team-docs", memories=3),
            MemoriesWrittenLeft(namespace="kim", memories=1),
        ]
        steps = self

        async def listed_subject(org: str, person: str) -> str | None:
            return "kim" if person.lower() in ("kim", "kim@acme.example") else None

        async def spellings(org: str, subject: str, **_: Any) -> list[str]:
            return [subject, "kim@acme.example"]

        async def owned_by(org: str, owners: list[str], **_: Any) -> list[tuple[str, str]]:
            return [(ns, o) for ns, o in _OWNED if o in owners]

        async def shows(gate: Any, ns: str) -> bool:
            return ns not in steps.hidden

        async def org_here(org: str, **_: Any) -> dict[str, Any]:
            return {"cell": ""}

        async def remove(org: str, subject: str, actor: str, *, keep_one: bool) -> bool:
            assert keep_one
            if steps.last_admin:
                raise org_admins.last_admin(org, subject)
            if not steps.org_admin:
                raise NotFoundError(f"{subject!r} is not an org admin of org {org!r}")
            steps.calls.append(("org_admin.remove", subject, actor))
            return True

        async def revoke_in_org(org: str, subject: str, *, by: str, reason: str) -> list[Any]:
            steps.calls.append(("revoke_in_org", subject, by))
            ended = [subject_revocation.Revoked({}, False, True, None, 2, 1)]
            return [(subject, ended[0]), ("kim@acme.example", ended[0])]

        async def revoke_subject(org: str, subject: str, *, actor: str, **_: Any) -> int:
            steps.calls.append(("grants.revoke", subject))
            return 2 if subject == "kim" else 1

        async def erase_namespaces(org: str, names: list[str], **kw: Any) -> Any:
            assert kw["external"] is True
            steps.calls.append(("erase_namespaces", tuple(names)))
            return erasure.ErasureRequestOutput(
                erasure_id="e-own", status="completed", steps=[], requested_at="2026-01-01T00:00Z"
            )

        async def erase_user(org: str, user_id: str, *, requester: str) -> Any:
            steps.calls.append(("erase_user", "user_id", user_id))
            return erasure.ErasureRequestOutput(
                erasure_id="e-rows", status="completed", steps=[], requested_at="2026-01-01T00:00Z"
            )

        async def written_left(op: str, org: str, user_id: str) -> Any:
            steps.calls.append(("written_left", op, user_id))
            return list(steps.left), False

        async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
            steps.calls.append(("release", namespace))
            return object()

        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(grants, "listed_subject", listed_subject)
        monkeypatch.setattr(aliases, "spellings", spellings)
        monkeypatch.setattr(namespaces_repo, "owned_by", owned_by)
        monkeypatch.setattr(person_remove, "org_wide_read_shows", shows)
        monkeypatch.setattr(org_admins, "kept", lambda: True)
        monkeypatch.setattr(org_admin_changes, "org_here", org_here)
        monkeypatch.setattr(org_admin_changes, "remove", remove)
        monkeypatch.setattr(subject_revocation, "revoke_in_org", revoke_in_org)
        monkeypatch.setattr(grants, "revoke_subject", revoke_subject)
        monkeypatch.setattr(namespace_purge, "erase_namespaces", erase_namespaces)
        monkeypatch.setattr(namespace_purge, "erase_user", erase_user)
        monkeypatch.setattr(erasure, "written_left", written_left)
        monkeypatch.setattr(person_remove, "release_claim", release_claim)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Steps]:
    try:
        yield _Steps(monkeypatch)
    finally:
        set_current_auth(None)  # what `_as` set


def _as(token: str) -> None:
    set_current_auth(verify_token(token))


def _org_admin(org: str = "acme", **kw: Any) -> str:
    return mint_token("boss", org, ["*"], ["org_admin"], is_service_account=False, **kw)


def _remove(**kw: Any) -> Any:
    return asyncio.run(
        person_remove.handle_remove(PersonRemoveInput(org="acme", subject="kim", **kw))
    )


def test_each_step_runs_in_order(steps: _Steps) -> None:
    """The org admin row, the revocation, the grants under each spelling, the erasure of
    the person's own namespaces, what they left in shared ones, then the release. Fails
    when a step is missing, runs out of order, or the release comes before the erasure,
    whose namespaces it would no longer find on a retry."""
    _as(_org_admin())
    _remove()
    assert steps.calls == [
        ("org_admin.remove", "kim", "human:boss"),
        ("revoke_in_org", "kim", "human:boss"),
        ("grants.revoke", "kim"),
        ("grants.revoke", "kim@acme.example"),
        ("erase_namespaces", tuple(_OWN)),
        ("written_left", "person.remove", "kim"),
        *[("release", ns) for ns in _OWN],
    ]


def test_the_last_org_admin_is_refused_before_any_step(steps: _Steps) -> None:
    steps.last_admin = True
    _as(_org_admin())
    with pytest.raises(PreconditionFailedError) as e:
        _remove()
    assert e.value.extra.get("reason") == "last_org_admin"
    assert steps.calls == []


def test_a_person_with_no_org_admin_row_is_removed_all_the_same(steps: _Steps) -> None:
    steps.org_admin = False
    _as(_org_admin())
    out = _remove()
    assert not out.org_admin_revoked and "org_admin.remove" not in steps.names()
    assert "revoke_in_org" in steps.names()


def test_a_deployment_that_keeps_no_org_admins_skips_the_row(steps, monkeypatch) -> None:
    """Postgres with no router keeps no org admin rows: nothing to refuse or revoke."""
    monkeypatch.setattr(org_admins, "kept", lambda: False)
    _as(_org_admin())
    assert not _remove().org_admin_revoked
    assert steps.names()[0] == "revoke_in_org"


@pytest.mark.parametrize("erase_rows", [False, True])
def test_the_answer_and_the_audit_row_carry_each_steps_counts(steps, erase_rows) -> None:
    """One erasure id without `erase_rows`, two with it, each its own receipt; the counts
    of the revocation, the grants and the release in the answer and in the audit row."""
    _as(_org_admin())
    out = _remove(erase_rows=erase_rows)
    ids = ["e-own", "e-rows"] if erase_rows else ["e-own"]
    assert out.erasure_ids == ids
    assert (out.subject, out.org_admin_revoked) == ("kim", True)
    assert out.subjects == ["kim", "kim@acme.example"]
    assert (out.sessions, out.tokens, out.grants_revoked) == (4, 2, 3)
    assert out.released == out.erased_namespaces == _OWN
    assert ("erase_user" in steps.names()) is erase_rows
    if erase_rows:
        assert ("erase_user", "user_id", "kim") in steps.calls
    row = person_remove.audit_subject(
        PersonRemoveInput(org="acme", subject="kim", erase_rows=erase_rows),
        out.model_dump(mode="json"),
    )
    assert row == {
        "org": "acme",
        "subject": "kim",
        "erase_rows": erase_rows,
        "org_admin_revoked": True,
        "sessions": 4,
        "tokens": 2,
        "grants_revoked": 3,
        "released": _OWN,
        "erasure_ids": ids,
    }


@pytest.mark.parametrize("erase_rows", [False, True])
def test_memories_written_left_names_the_shared_namespaces(steps, erase_rows) -> None:
    """Read whatever `erase_rows` says, after the erasures: the shared namespaces where rows
    the person filed under another user id remain, never one of their own just erased."""
    _as(_org_admin())
    out = _remove(erase_rows=erase_rows)
    assert out.memories_written_left == [MemoriesWrittenLeft(namespace="team-docs", memories=3)]
    assert not out.memories_written_left_truncated
    names = steps.names()
    assert names.index("written_left") > names.index("erase_namespaces")
    assert names.index("written_left") < names.index("release")


def test_a_person_with_no_own_namespace_starts_no_namespace_erasure(steps, monkeypatch) -> None:
    async def nothing(org: str, owners: list[str], **_: Any) -> list[tuple[str, str]]:
        return [("team-docs", "kim")]

    monkeypatch.setattr(namespaces_repo, "owned_by", nothing)
    _as(_org_admin())
    out = _remove()
    assert out.erasure_ids == [] and out.released == [] and out.erased_namespaces == []


def test_a_restricted_own_namespace_the_caller_cannot_read_refuses_first(steps) -> None:
    steps.hidden = {"personal-kim"}
    _as(_org_admin())
    with pytest.raises(AuthInsufficientError, match="personal-kim"):
        _remove()
    assert steps.calls == []


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: _org_admin("globex"), id="an org admin of another org"),
        pytest.param(lambda: _org_admin(creator="boss"), id="a delegated org admin token"),
        pytest.param(
            lambda: mint_token("ops", "acme", ["*"], ["platform_admin"]), id="a platform admin"
        ),
        pytest.param(
            lambda: mint_token("lee", "acme", ["*"], ["writer"], is_service_account=False),
            id="a member",
        ),
    ],
)
def test_only_an_org_admin_of_the_org_on_its_own_token_removes(steps, token) -> None:
    _as(token())
    with pytest.raises(AuthInsufficientError):
        _remove()
    assert steps.calls == []


@pytest.mark.parametrize("subject", ["sa:acme-ci", "user:kim", "platform:ops", "everyone"])
def test_a_subject_no_person_spells_is_refused(steps, subject) -> None:
    _as(_org_admin())
    with pytest.raises(ValidationError):
        asyncio.run(person_remove.handle_remove(PersonRemoveInput(org="acme", subject=subject)))
    assert steps.calls == []


def test_a_name_nobody_in_the_org_holds_answers_404(steps) -> None:
    _as(_org_admin())
    with pytest.raises(NotFoundError):
        asyncio.run(person_remove.handle_remove(PersonRemoveInput(org="acme", subject="zed")))
    assert steps.calls == []


def test_an_email_names_the_person_by_their_stored_subject(steps) -> None:
    _as(_org_admin())
    out = asyncio.run(
        person_remove.handle_remove(PersonRemoveInput(org="acme", subject="Kim@acme.example"))
    )
    assert out.subject == "kim" and ("revoke_in_org", "kim", "human:boss") in steps.calls


def test_end_access_never_refuses_the_last_org_admin(steps) -> None:
    """What SCIM's delete shares: tokens, sessions, connections, the tokens they made and
    their grants end, and no org admin row is read or revoked."""
    steps.last_admin = True
    ended = asyncio.run(person_remove.end_access("acme", "kim", by="scim"))
    assert steps.names() == ["revoke_in_org", "grants.revoke", "grants.revoke"]
    assert (ended.sessions, ended.tokens, ended.grants) == (4, 2, 3)


def test_own_namespaces_are_the_persons_own_places_alone(steps) -> None:
    own = asyncio.run(person_remove.own_namespaces("acme", ["kim", "kim@acme.example"]))
    assert own == _OWN
