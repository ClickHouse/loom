"""`person.remove`: an org admin removes a person from its own org in one call.

The directory and the rows are faked at the store reads the real resolution makes
(`aliases._rows`, `alias_rows.admitted`, `namespaces.account_handle`,
`grants.granted_spelling`, `owned_by`, `grant_spellings_in_org`) and at the holders read of
the user erasure's spellings (`alias_rows.holders_of`), so the tests read which spellings
and rows a removal reaches, the order the steps run in, what is refused before any of them,
and what the answer and the audit row carry. Each step's own writes are faked at the helper
it calls; their stores are their own tests' (`test_admin_revoke_subject.py`, `test_scim.py`,
the erasure suites), and the integration test runs the whole call in both storage modes
(`tests/integration/test_person_remove.py`)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import alias_rows, aliases, revocation, subject_revocation
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import mint_token, verify_token
from server.core import org_admins
from server.core.errors import (
    BACKEND_NOT_NOW,
    AuthInsufficientError,
    BackendTimeoutError,
    BackendUnavailableError,
    LoomServerError,
    NamespaceNotFoundError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
    classified,
    handler_failure_detail,
)
from server.erasure.api.erasure import MemoriesWrittenLeft
from server.erasure.app import handlers as erasure
from server.erasure.app import namespace_purge, saga_steps
from server.identity.api import ops_person
from server.identity.api.models_person import PersonRemoveInput
from server.identity.app import grants, org_admin_changes, person_remove
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

# The accounts that tie spellings: kim's, whose email a link verified, and bob's, whose
# self-signup typed alice's address, which nothing verified.
_ACCOUNTS = [
    {"owner_email": "kim", "contact_email": "kim@acme.example", "verified": True},
    {"owner_email": "bob", "contact_email": "alice@acme.example", "verified": False},
]
# Each row's (namespace, owner): kim's account, named after her; the namespaces Loom
# provisioned for kim's and alice's emails when a caller acted as each; a shared one kim
# registered, which stays the org's; and bob's account.
_OWNED = [
    ("bob", "bob"),
    ("kim", "kim"),
    ("personal-alice", "alice@acme.example"),
    ("personal-kim", "kim@acme.example"),
    ("team-docs", "kim"),
]
_KIM = ["kim", "kim@acme.example"]
# The account last: its release clears the contact email a retry ties kim's address with.
_OWN = ["personal-kim", "kim"]
# What a refusal after kim's account's release asks for: a removal for each spelling, since
# that release untied her email from her.
_RESEND = "send the removal again for each of 'kim', 'kim@acme.example'"
# What a failed last revocation adds: a platform admin's revocation of what no answer names,
# up to the current time, as the removal's own.
_BY_PLATFORM_ADMIN = (
    "a platform admin revokes in org 'acme', up to the current time with "
    "/v1/admin/revoke_subject as the removal's revocation does, each spelling that no "
    "removal's answer names among those it revoked (Deprovisioning without SCIM, in the "
    "single sign-on guide)"
)


class _Steps:
    """The directory, the rows and every step `person.remove` takes, each step recording
    its call in `calls`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.accounts = list(_ACCOUNTS)
        self.aliases: list[tuple[str, str]] = []  # verified (person, address) pairs
        self.owned = list(_OWNED)
        self.admins = {"kim", "boss"}  # the org's live org admin rows
        # Live grant subjects.
        self.grants = ["kim", "Kim", "KIM@acme.example", "bob", "alice@acme.example", "lee"]
        self.status = {"e-own": "completed", "e-rows": "completed", "e-new": "completed"}
        self.hidden: set[str] = set()  # own namespaces the caller's org-wide read hides
        # (namespace, owner) rows a token kim got after the first revocation makes before
        # her account's release (`make`), each with its admin grant.
        self.made: list[tuple[str, str]] = []
        self.cutoffs: list[datetime | None] = []  # each revocation's `at`: None is outright
        self.left = [
            MemoriesWrittenLeft(namespace="team-docs", memories=3),
            MemoriesWrittenLeft(namespace="kim", memories=1),
        ]
        steps = self

        async def rows(org: str, subject: str, ch: Any = None, **kw: Any) -> list[Any]:
            wanted = subject.lower()
            found = [
                {"owner_email": a["owner_email"], "contact_email": a["contact_email"]}
                for a in steps.accounts
                if (a["verified"] or not kw.get("verified", True))
                and wanted in (a["owner_email"], a["contact_email"])
            ]
            if not kw.get("with_aliases"):
                return found
            # The aliases at the subject's address, of it, or of the accounts it ties.
            persons = {wanted, *(r["owner_email"] for r in found)}
            return found + [
                {"owner_email": p, "contact_email": a, "alias": True}
                for p, a in steps.aliases
                if a == wanted or p in persons
            ]

        async def admitted(org: str, pairs: Any, ch: Any, **_: Any) -> dict[tuple[str, str], str]:
            return {pair: pair[0] for pair in pairs}

        async def holders_of(org: str, names: Any, ch: Any) -> dict[str, set[str]]:
            # An account holds its handle in any state and its contact email once verified.
            held: dict[str, set[str]] = {}
            for a in steps.accounts:
                for name in (a["owner_email"], a["contact_email"] if a["verified"] else ""):
                    if name in names:
                        held.setdefault(name, set()).add(a["owner_email"])
            return held

        async def account_handle(org: str, subject: str, **_: Any) -> str | None:
            owners = sorted({o for _, o in steps.owned if o.lower() == subject.lower()})
            return owners[0] if owners else None

        async def granted_spelling(org: str, subject: str, **_: Any) -> str | None:
            held = sorted(g for g in steps.grants if g.lower() == subject.lower())
            return held[0] if held else None

        async def owned_by(org: str, owners: list[str], **_: Any) -> list[tuple[str, str]]:
            steps.calls.append(("owned_by", tuple(owners)))
            return sorted((ns, o) for ns, o in steps.owned if o in owners)

        async def grant_spellings_in_org(org: str, subjects: list[str], **_: Any) -> list[str]:
            wanted = {s.lower() for s in subjects}
            return sorted({g for g in steps.grants if g.lower() in wanted})

        async def shows(gate: Any, ns: str) -> bool:
            return ns not in steps.hidden

        async def org_here(org: str, **_: Any) -> dict[str, Any]:
            return {"cell": ""}

        async def admins(org: str) -> set[str]:
            return set(steps.admins)

        async def remove(org: str, subject: str, actor: str, *, keep_one: bool) -> bool:
            assert keep_one
            steps.calls.append(("org_admin.remove", subject, actor))
            steps.admins.discard(subject)
            return True

        async def revoke_spellings(
            org: str, names: list[str], *, by: str, reason: str, at: datetime | None
        ) -> Any:
            steps.calls.append(("revoke", tuple(names), by))
            steps.cutoffs.append(at)
            ended = subject_revocation.Revoked({}, False, at is None, at, 2, 1)
            return [(s, ended) for s in names]

        async def revoke_subject(org: str, subject: str, *, actor: str, **_: Any) -> int:
            steps.calls.append(("grants.revoke", subject))
            revoked = steps.grants.count(subject)
            steps.grants = [g for g in steps.grants if g != subject]
            return revoked

        async def erase_namespaces(org: str, names: list[str], **kw: Any) -> Any:
            assert kw["external"] is True and kw["answers_its_id"] is True
            first = "erase_namespaces" not in steps.names()
            steps.calls.append(("erase_namespaces", tuple(names)))
            return _erasure("e-own" if first else "e-new")

        async def erase_user(org: str, user_id: str, *, requester: str) -> Any:
            steps.calls.append(("erase_user", user_id))
            return _erasure("e-rows")

        def _erasure(erasure_id: str) -> Any:
            return erasure.ErasureRequestOutput(
                erasure_id=erasure_id,
                status=steps.status[erasure_id],
                steps=[],
                requested_at="2026-01-01T00:00Z",
            )

        async def written_left(op: str, org: str, user_id: str, *, spellings: Any) -> Any:
            steps.calls.append(("written_left", op, user_id, tuple(spellings)))
            return list(steps.left), False

        async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
            if namespace == "kim":
                steps.make()
            steps.calls.append(("release", namespace))
            # The release blanks the owner and the contact email, so no later read finds the
            # namespace by its owner, nor ties the account's address to its handle.
            steps.owned = [(ns, o) for ns, o in steps.owned if ns != namespace]
            steps.accounts = [a for a in steps.accounts if a["owner_email"] != namespace]
            return object()

        async def note_restricted_access(auth: Any, *, op: str, namespace: str, **kw: Any) -> bool:
            assert auth is not None and kw == {"org": "acme", "transport": "op"}
            steps.calls.append(("note", op, namespace))
            return True

        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(aliases, "_rows", rows)
        monkeypatch.setattr(alias_rows, "admitted", admitted)
        monkeypatch.setattr(alias_rows, "holders_of", holders_of)
        monkeypatch.setattr(saga_steps, "_default_client", lambda: None)
        monkeypatch.setattr(namespaces_repo, "account_handle", account_handle)
        monkeypatch.setattr(grants_repo, "granted_spelling", granted_spelling)
        monkeypatch.setattr(namespaces_repo, "owned_by", owned_by)
        monkeypatch.setattr(grants_repo, "grant_spellings_in_org", grant_spellings_in_org)
        monkeypatch.setattr(person_remove, "org_wide_read_shows", shows)
        monkeypatch.setattr(org_admins, "kept", lambda: True)
        monkeypatch.setattr(org_admins, "admins", admins)
        monkeypatch.setattr(org_admin_changes, "org_here", org_here)
        monkeypatch.setattr(org_admin_changes, "remove", remove)
        monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
        monkeypatch.setattr(grants, "revoke_subject", revoke_subject)
        monkeypatch.setattr(namespace_purge, "erase_namespaces", erase_namespaces)
        monkeypatch.setattr(erasure, "erase_user", erase_user)
        monkeypatch.setattr(erasure, "written_left", written_left)
        monkeypatch.setattr(person_remove, "release_claim", release_claim)
        monkeypatch.setattr(person_remove, "note_restricted_access", note_restricted_access)

    def make(self) -> None:
        """What a token kim got after the first revocation makes: each of `made`, with its
        admin grant."""
        for ns, owner in self.made:
            self.owned.append((ns, owner))
            self.grants.append(owner)
        self.made = []

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def changes(self) -> list[tuple[Any, ...]]:
        """The calls that change something: every one but the reads."""
        return [c for c in self.calls if c[0] not in ("owned_by", "written_left")]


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


def _remove(subject: str = "kim", **kw: Any) -> Any:
    _as(_org_admin())
    return asyncio.run(
        person_remove.handle_remove(PersonRemoveInput(org="acme", subject=subject, **kw))
    )


def test_each_step_runs_in_order(steps: _Steps) -> None:
    """The org admin row, the revocation, the grants under each spelling in any case, the
    erasure of the person's own namespaces, the release, each noted as an access to a
    restricted namespace where it is one, the revocation after it, the grants and the
    namespaces read again, then what they left in shared ones. Fails when a step is missing
    or runs out of order: a release before the erasure, or kim's account released before
    her provisioned namespace, leaves a retry unable to find what is left (the release
    clears the owner and the contact email that tie it to her)."""
    _remove()
    assert steps.calls == [
        ("owned_by", tuple(_KIM)),
        ("org_admin.remove", "kim", "human:boss"),
        ("revoke", tuple(_KIM), "human:boss"),
        ("grants.revoke", "KIM@acme.example"),
        ("grants.revoke", "Kim"),
        ("grants.revoke", "kim"),
        ("erase_namespaces", tuple(_OWN)),
        ("note", "person.remove", "personal-kim"),
        ("release", "personal-kim"),
        ("note", "person.remove", "kim"),
        ("release", "kim"),
        ("revoke", tuple(_KIM), "human:boss"),
        ("owned_by", tuple(_KIM)),
        ("written_left", "person.remove", "kim", tuple(_KIM)),
    ]


def test_the_revocation_has_a_cutoff_never_outright(steps: _Steps) -> None:
    """The person is revoked up to now, as the org admin's own revocation always is: no
    request lifts a revocation, so an outright one would bar their handle and verified
    addresses from the org for good, which only a platform admin decides. Fails when the
    removal revokes outright (`at` None)."""
    before = datetime.now(UTC)
    _remove()
    assert len(steps.cutoffs) == 2
    for at in steps.cutoffs:
        assert at is not None and before < at <= revocation.from_now_on()


def test_the_last_revocation_ends_a_sign_in_before_the_release(steps, monkeypatch) -> None:
    """Until the release clears kim's password and single sign-on link, she signs in again
    past the first cutoff, so the spellings are revoked once more after the release, up to
    a later instant. A person with nothing to release is revoked once. Fails when the last
    revocation is missing, runs before a release, or reuses the first cutoff: a sign-in in
    between would keep a 365-day token."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def from_now_on() -> datetime:  # a second later after each release
        return start + timedelta(seconds=steps.names().count("release"))

    monkeypatch.setattr(revocation, "from_now_on", from_now_on)
    out = _remove()
    backwards = steps.names()[::-1]
    assert backwards.count("revoke") == 2
    assert backwards.index("revoke") < backwards.index("release")  # the last one after
    assert steps.cutoffs == [start, start + timedelta(seconds=2)]
    assert (out.sessions, out.tokens) == (4, 2)  # the last one's counts, not both summed
    steps.calls.clear()
    out = _remove("lee")
    assert out.released == [] and steps.names().count("revoke") == 1


@pytest.mark.parametrize("erase_rows", [False, True])
def test_what_a_token_from_the_window_made_is_read_again_and_removed(steps, erase_rows) -> None:
    """kim signed in again after the first revocation, and before her account's release
    the token registered `team-x` and was given `personal-kim-abc123` (the first name is
    released and stays taken), each with an admin grant. After the last revocation the
    grants are revoked and the namespaces read once more: the new own namespace is erased
    under one more id, after the `erase_rows` one, released and followed by one more
    revocation, and the shared one is listed. Fails when the removal reads once, which
    leaves both namespaces and their admin grants live under kim's spelling."""
    steps.made = [("personal-kim-abc123", "kim"), ("team-x", "kim")]
    steps.left.append(MemoriesWrittenLeft(namespace="personal-kim-abc123", memories=2))
    steps.left.append(MemoriesWrittenLeft(namespace="team-x", memories=1))
    out = _remove(erase_rows=erase_rows)
    new = "personal-kim-abc123"
    assert out.erased_namespaces == out.released == [*_OWN, new]
    ids = ["e-own", "e-rows", "e-new"] if erase_rows else ["e-own", "e-new"]
    assert out.erasure_ids == ids
    assert out.shared_owned == ["team-docs", "team-x"]
    assert out.grants_revoked == 5  # three before, then the two admin grants
    assert steps.changes()[-6:] == [
        ("revoke", tuple(_KIM), "human:boss"),
        ("grants.revoke", "kim"),
        ("erase_namespaces", (new,)),
        ("note", "person.remove", new),
        ("release", new),
        ("revoke", tuple(_KIM), "human:boss"),
    ]
    assert steps.names().count("revoke") == 3
    assert out.memories_written_left == [
        MemoriesWrittenLeft(namespace="team-docs", memories=3),
        MemoriesWrittenLeft(namespace="team-x", memories=1),
    ]


def test_an_own_namespace_made_by_a_person_who_had_none_is_removed(steps, monkeypatch) -> None:
    """kim holds grants and no namespace of her own. Once her grants are revoked, a token
    an upstream minter issued her after the first revocation is given `personal-kim`
    (Loom provisions one for a person with no live grant). The second read finds it: it
    is erased, released and followed by a revocation, and its admin grant is revoked.
    Fails when the removal reads her namespaces only before its first step."""
    steps.owned = [("team-docs", "kim")]
    steps.made = [("personal-kim", "kim")]
    revoke = grants.revoke_subject

    async def revoke_subject(org: str, subject: str, **kw: Any) -> int:
        revoked = await revoke(org, subject, **kw)
        if not any(g.lower() in _KIM for g in steps.grants):  # her last grant is gone
            steps.make()
        return revoked

    monkeypatch.setattr(grants, "revoke_subject", revoke_subject)
    out = _remove()
    assert out.erased_namespaces == out.released == ["personal-kim"]
    assert out.erasure_ids == ["e-own"] and out.grants_revoked == 4
    assert steps.changes()[-5:] == [
        ("grants.revoke", "kim"),
        ("erase_namespaces", ("personal-kim",)),
        ("note", "person.remove", "personal-kim"),
        ("release", "personal-kim"),
        ("revoke", tuple(_KIM), "human:boss"),
    ]
    assert steps.names().count("revoke") == 2


def test_a_restricted_namespace_from_the_window_names_each_spelling(steps) -> None:
    """The window token's subject was kim's verified email, and `personal-kim-abc123`, owned
    under it, is restricted with no grant of the caller's: the second read refuses it with
    403 before its erasure, as the first read would. Her account's release untied the email
    from her by then, so the 403 names a removal for each spelling, and the removal of the
    email, once the org admin granted itself access, erases and releases it. Fails when the
    403 says to remove the person: a removal of kim no longer reaches it."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    steps.hidden = {new}
    with pytest.raises(AuthInsufficientError, match=new) as e:
        _remove()
    assert e.value.message.endswith(f"then {_RESEND}")
    assert (e.value.extra["erasure_ids"], e.value.extra["released"]) == (["e-own"], _OWN)
    assert steps.changes()[-1] == ("grants.revoke", "kim@acme.example")
    steps.hidden = set()
    assert _remove("kim").subjects == ["kim"]
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]


@pytest.mark.parametrize("status", ["failed", "in_progress"])
def test_an_erasure_from_the_window_that_did_not_complete_names_each_spelling(
    steps, status
) -> None:
    """The window token's subject was kim's verified email, it was given
    `personal-kim-abc123`, and the second read's erasure of it does not complete. The 503
    comes before its release and one more revocation, with the first read's namespaces and
    kim's account released by then, which untied the email from her: it names a removal for
    each spelling, and the removal of the email erases and releases the namespace. Fails
    when the 503 says only to send the removal again: a removal of kim no longer reaches
    it."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    steps.status["e-new"] = status
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.extra.get("reason") == "erasure_unfinished"
    assert e.value.message == (
        f"erasure e-new is {status}, so the release after it did not run: read it with "
        f"erasure.status, then {_RESEND}"
    )
    assert [c[1] for c in steps.calls if c[0] == "release"] == _OWN
    assert steps.names().count("revoke") == 2
    steps.calls.clear()
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]


def test_a_failed_release_in_the_second_round_names_each_spelling(steps, monkeypatch) -> None:
    """The window token's subject was kim's verified email, it was given two namespaces, and
    the release of the first fails before it rewrote the row: the 503 names that namespace,
    the release that finishes it and a removal for each spelling, and the revocation after
    it runs all the same, as in the first round. A removal of the email then releases both:
    the second was erased but never released. Fails when the 503 says only to send the
    removal again, since a removal of kim no longer reaches them, or when the second round
    skips that revocation."""
    first, second = "personal-kim-abc123", "personal-kim-def456"
    steps.made = [(first, "kim@acme.example"), (second, "kim@acme.example")]
    release = person_remove.release_claim
    failed: list[str] = []

    async def release_claim(*, org: str, namespace: str, **kw: Any) -> Any:
        if namespace == first and not failed:
            failed.append(namespace)
            raise BackendUnavailableError("the release did not finish")
        return await release(org=org, namespace=namespace, **kw)

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message.startswith(
        f"the release of '{first}' in org 'acme' did not finish: {_RESEND}, and unless a "
        f"removal's answer names '{first}' among the namespaces it released, release "
        f"'{first}' with /v1/admin/claim_release"
    )
    assert steps.changes()[-3:] == [
        ("erase_namespaces", (first, second)),
        ("note", "person.remove", first),
        ("revoke", tuple(_KIM), "human:boss"),
    ]
    assert steps.names().count("revoke") == 3
    steps.calls.clear()
    assert _remove("kim@acme.example").released == [first, second]


@pytest.mark.parametrize(
    "unread",
    [
        None,
        ClassificationUnavailable("the repository registry could not be read"),
        BackendUnavailableError("the grant map could not be read"),
        OverloadedError("every pooled connection was busy", retry_after_s=5),
        BackendTimeoutError("the label state read ran past its deadline"),
    ],
    ids=["undecided", "repository registry", "grant map", "overloaded", "timed out"],
)
def test_a_read_check_from_the_window_that_fails_names_each_spelling(
    steps, monkeypatch, caplog, unread
) -> None:
    """The window token's subject was kim's verified email, and whether the caller reads
    `personal-kim-abc123`, owned under it, could not be read: the 503 comes before its
    erasure and names a removal for each spelling, and the removal of the email erases and
    releases it. Fails when the 503 says only to retry, or is the store's error as it is,
    since a removal of kim no longer reaches it, when it carries no `removal_unfinished`,
    whose words the dashboard shows as they are, when the log loses the store's error the
    503 drops, which a busy pool or a read past its deadline is too, or when the 503 drops
    the wait a busy pool asks for."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    shows = person_remove.org_wide_read_shows

    async def unread_shows(gate: Any, ns: str) -> bool | None:
        if ns != new:
            return await shows(gate, ns)
        if unread is not None:
            raise unread
        return None

    monkeypatch.setattr(person_remove, "org_wide_read_shows", unread_shows)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message.endswith(f"; {_RESEND}")
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert e.value.extra["retry_after_s"] == (5 if isinstance(unread, OverloadedError) else 1)
    assert steps.changes()[-1] == ("grants.revoke", "kim@acme.example")
    if isinstance(unread, BACKEND_NOT_NOW):
        assert any(r.exc_info and r.exc_info[1] is unread for r in caplog.records)
    monkeypatch.setattr(person_remove, "org_wide_read_shows", shows)
    steps.calls.clear()
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]


@pytest.mark.parametrize(
    ("store", "read"),
    [(grants_repo, "grant_spellings_in_org"), (namespaces_repo, "owned_by")],
    ids=["grant pass", "namespace read"],
)
def test_a_second_read_that_fails_names_each_spelling(steps, monkeypatch, store, read) -> None:
    """The window token's subject was kim's verified email, and it was given
    `personal-kim-abc123` with an admin grant. After the last revocation the grant pass or
    the read of her namespaces fails: kim's account's release untied the email from her by
    then, so the 503 names a removal for each spelling, and the removal of the email revokes
    the grant, erases and releases the namespace. Fails when the store's error is answered
    as it is, which names no spelling: a removal of kim no longer reaches them."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    real = getattr(store, read)
    reads: list[str] = []

    async def fails_second(org: str, names: list[str], **kw: Any) -> Any:
        reads.append(org)
        if len(reads) == 2:  # the one after the last revocation
            raise BackendUnavailableError("the store is down")
        return await real(org, names, **kw)

    monkeypatch.setattr(store, read, fails_second)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message == (
        "the second revocation of the person's grants or the second read of their namespaces "
        f"did not finish: {_RESEND}"
    )
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert (e.value.extra["erasure_ids"], e.value.extra["released"]) == (["e-own"], _OWN)
    assert [c[1] for c in steps.calls if c[0] == "release"] == _OWN
    monkeypatch.setattr(store, read, real)
    assert _remove("kim").subjects == ["kim"]
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]
    assert not [g for g in steps.grants if g.lower() in _KIM]


_ROLLOUT = "not every replica skips documents under legal hold in an erasure yet"
_UNTOLD = "cannot erase in 'acme': Loom could not tell which namespaces this caller may read"
_HIDDEN = "'personal-kim-abc123' is not a namespace of org 'acme'"


@pytest.mark.parametrize(
    ("failure", "wait"),
    [
        (RuntimeError("the journal write failed"), 1),
        (OverloadedError(_ROLLOUT, retry_after_s=30), 30),
        (AuthInsufficientError(_UNTOLD), 1),
        (NamespaceNotFoundError(_HIDDEN), 1),
    ],
    ids=["raw", "rollout", "unread grant", "hidden"],
)
def test_an_erasure_from_the_window_that_fails_before_it_answers_names_each_spelling(
    steps, monkeypatch, caplog, failure, wait
) -> None:
    """The window token's subject was kim's verified email, it was given
    `personal-kim-abc123`, and the second read's erasure of it fails before it answers: a
    store's error, a refusal while a rollout runs, or a refusal of its authorization, whose
    read changed since the read check before it. The 503 comes before its release, after
    kim's account's release untied the email from her, so it names a removal for each
    spelling, with a refusal's wait, and the removal of the email erases and releases the
    namespace. Fails when the error is answered as it is, which names no spelling: a
    removal of kim no longer reaches it; or when the message carries the cause's own text,
    which asks for some other step, or the log loses it."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    erase = namespace_purge.erase_namespaces

    async def erase_namespaces(org: str, names: list[str], **kw: Any) -> Any:
        if names == [new]:
            raise failure
        return await erase(org, names, **kw)

    monkeypatch.setattr(namespace_purge, "erase_namespaces", erase_namespaces)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message == (
        f"the erasure of '{new}' failed before it answered, so the release after it did not "
        f"run: {_RESEND}"
    )
    assert e.value.extra["retry_after_s"] == wait
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert any(r.exc_info and r.exc_info[1] is failure for r in caplog.records)
    assert [c[1] for c in steps.calls if c[0] == "release"] == _OWN
    monkeypatch.setattr(namespace_purge, "erase_namespaces", erase)
    steps.calls.clear()
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]


def test_a_failed_last_revocation_in_the_second_round_names_the_spellings(
    steps, monkeypatch
) -> None:
    """The revocation after the second round's release fails: the 503 names a removal for
    each of kim's spellings and a platform admin's revocation, as the first round's does.
    Fails when the store's error is answered as it is."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim")]
    fake = subject_revocation.revoke_spellings

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if steps.names().count("revoke") == 2:  # the one after the second round's release
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError, match="revocation after the release") as e:
        _remove()
    assert e.value.message.endswith(f"{_RESEND}, and {_BY_PLATFORM_ADMIN}")
    assert steps.changes()[-1] == ("release", new)


def test_a_release_that_fails_still_ends_a_sign_in_before_it(steps, monkeypatch) -> None:
    """A release of kim's account can fail after it rewrote the row, leaving her holding
    nothing, so a retry answers 404 before any revocation: the last revocation runs all the
    same, after the release, and the 503 names the account and the release that finishes
    it. Fails when the last revocation runs only once every release finished, since a
    sign-in after the first cutoff would keep a 365-day token, or when the 503 is the
    release's own, whose retry a repeat of the removal never reaches."""

    async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
        steps.calls.append(("release", namespace))
        if namespace == "kim":
            raise BackendUnavailableError("the release of acme/kim did not finish")
        return object()

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert "release of 'kim' in org 'acme'" in e.value.message
    assert "unless a removal's answer names 'kim' among the namespaces it released" in (
        e.value.message
    )
    assert "/v1/admin/claim_release" in e.value.message
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert e.value.extra["erasure_ids"] == ["e-own"]
    assert e.value.extra["released"] == ["personal-kim"]
    assert steps.changes()[-2:] == [("release", "kim"), ("revoke", tuple(_KIM), "human:boss")]
    assert steps.names().count("revoke") == 2


def test_an_account_release_cut_off_after_its_rewrite_names_each_spelling(
    steps, monkeypatch
) -> None:
    """The release of kim's account rewrote the row, which untied her email from her, then
    failed, and a token she got after the first revocation was given
    `personal-kim-abc123` under her email before it. The 503 names a removal for each
    spelling: a resend of kim finds only `team-docs`, and the removal of the email erases
    and releases the namespace. Fails when the 503 says only to send the removal again,
    which never reaches it."""
    new = "personal-kim-abc123"
    steps.made = [(new, "kim@acme.example")]
    release = person_remove.release_claim

    async def release_claim(*, org: str, namespace: str, **kw: Any) -> Any:
        released = await release(org=org, namespace=namespace, **kw)
        if namespace == "kim":
            raise BackendUnavailableError("the wait for the revocation timed out")
        return released

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message.startswith(
        f"the release of 'kim' in org 'acme' did not finish: {_RESEND}, and unless"
    )
    out = _remove("kim")
    assert (out.subjects, out.erased_namespaces, out.released) == (["kim"], [], [])
    assert out.shared_owned == ["team-docs"]
    out = _remove("kim@acme.example")
    assert out.erased_namespaces == out.released == [new]


def test_a_last_revocation_that_fails_names_who_ends_the_tokens(steps, monkeypatch) -> None:
    """When the revocation after the release fails, the 503 names a removal for each of
    kim's spellings and a platform admin's revocation, up to the current time, of each that
    no removal's answer names. Her account's release untied her email from her, and she
    still owns `team-docs`: a removal of kim revokes kim alone, and one of her email answers
    404, which leaves the email to the platform admin. Fails when the store's error is
    answered as it is, which leaves the org admin no way to end a token from a sign-in in
    between, when the 503 names one removal, after which nothing revokes the email, or when
    it names the host command, which revokes for good. Its reason tells the dashboard to
    show its words alone."""
    fake = subject_revocation.revoke_spellings

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if "release" in steps.names():
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message.endswith(f"{_RESEND}, and {_BY_PLATFORM_ADMIN}")
    assert "loom revoke-token" not in e.value.message
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert steps.names()[-1] == "release"
    monkeypatch.setattr(subject_revocation, "revoke_spellings", fake)
    assert _remove("kim").subjects == ["kim"]
    with pytest.raises(NotFoundError):
        _remove("kim@acme.example")


def test_a_last_revocation_that_fails_names_one_spelling_as_one(steps, monkeypatch) -> None:
    """bob has one spelling, so the 503 names one removal of it, not one for "each of" a
    list."""
    fake = subject_revocation.revoke_spellings

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if "release" in steps.names():
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError) as e:
        _remove("bob")
    assert e.value.message.endswith(f"send the removal again for 'bob', and {_BY_PLATFORM_ADMIN}")


def test_a_refusal_names_an_address_once_whatever_its_case(steps, monkeypatch) -> None:
    """kim's account stores her verified email as `Kim@Acme.example`, so her spellings
    carry it and its lower case, as a revocation keys an address. The 503 of a failed last
    revocation names one removal for the address, since a removal finds its subject in any
    case. Fails when it names a removal for each case, the second of which redoes the first
    or answers 404."""
    steps.accounts[0] = {**steps.accounts[0], "contact_email": "Kim@Acme.example"}
    fake = subject_revocation.revoke_spellings

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if "release" in steps.names():
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert steps.calls[0] == ("owned_by", ("kim", "Kim@Acme.example", "kim@acme.example"))
    resend = "send the removal again for each of 'kim', 'Kim@Acme.example'"
    assert e.value.message.endswith(f"{resend}, and {_BY_PLATFORM_ADMIN}")


def test_a_last_revocation_that_fails_while_the_email_ties_kim_leaves_it_revoked(
    steps, monkeypatch
) -> None:
    """The release of `personal-kim` fails before kim's account is released, and so does the
    revocation after it: her email still ties her, so the removal of kim answers both
    spellings, and its release of her account leaves the email's own removal a 404. The 503
    asks a platform admin to revoke only a spelling no removal's answer names, which is none
    here. Fails when it asks for a revocation of each spelling whose removal answers 404,
    such as her address, which is revoked."""
    fake = subject_revocation.revoke_spellings
    release = person_remove.release_claim

    async def release_claim(*, org: str, namespace: str, **kw: Any) -> Any:
        if namespace == "personal-kim":
            raise BackendUnavailableError("the release did not finish")
        return await release(org=org, namespace=namespace, **kw)

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if steps.names().count("revoke") == 1:  # the one after the release
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert f"may still work: {_RESEND}; unless" in e.value.message
    assert e.value.message.endswith(f"; and {_BY_PLATFORM_ADMIN}")
    assert "release" not in steps.names()
    monkeypatch.setattr(person_remove, "release_claim", release)
    monkeypatch.setattr(subject_revocation, "revoke_spellings", fake)
    out = _remove("kim")
    assert out.subjects == _KIM and out.released == _OWN
    with pytest.raises(NotFoundError):
        _remove("kim@acme.example")


def test_a_release_and_a_last_revocation_that_both_fail_name_both_steps(steps, monkeypatch) -> None:
    """In a store outage the release of kim's account and the revocation after it fail
    together: the one 503 names the account and the release that finishes it, and kim's
    spellings and a platform admin's revocation. Fails when the revocation's 503 replaces
    the release's, since a repeat answers 404 and nothing tells the org admin the bots'
    tokens keep the account until a release ends them."""
    fake = subject_revocation.revoke_spellings

    async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
        steps.calls.append(("release", namespace))
        if namespace == "kim":
            raise BackendUnavailableError("the release of acme/kim did not finish")
        return object()

    async def revoke_spellings(org: str, names: list[str], **kw: Any) -> Any:
        if "release" in steps.names():
            raise BackendUnavailableError("the revocation store is down")
        return await fake(org, names, **kw)

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    message = e.value.message
    assert "release of 'kim' in org 'acme' did not finish" in message
    assert "unless a removal's answer names 'kim' among the namespaces it released" in message
    assert "/v1/admin/claim_release" in message
    assert f"may still work: {_RESEND}; unless" in message
    assert message.endswith(f"; and {_BY_PLATFORM_ADMIN}")
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert steps.changes()[-1] == ("release", "kim")


def test_a_release_that_fails_on_a_bug_logs_its_cause(steps, monkeypatch, caplog) -> None:
    """A release that fails on an error that is no Loom error, a bug, still answers the 503
    naming the release that finishes it, and the log keeps the cause with its traceback.
    Fails when the cause is dropped, which leaves nothing to say why the release failed."""

    async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
        raise KeyError("owner_email")

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    with caplog.at_level("ERROR", logger=person_remove.__name__):
        with pytest.raises(BackendUnavailableError, match="/v1/admin/claim_release"):
            _remove()
    (record,) = [r for r in caplog.records if "release of acme/personal-kim" in r.message]
    assert record.exc_info is not None and record.exc_info[0] is KeyError


def test_a_failed_release_goes_out_not_retryable(steps, monkeypatch) -> None:
    """person.remove is not idempotent, so its release 503 goes out `retryable: false` and
    no SDK resends it on its own. Fails when the op is declared idempotent: the SDKs resend
    the 503, and the resend's 404, or its answer with nothing released, hides the 503 that
    names `/v1/admin/claim_release`."""

    async def release_claim(*, org: str, namespace: str, **_: Any) -> Any:
        raise BackendUnavailableError("the release of acme/kim did not finish")

    monkeypatch.setattr(person_remove, "release_claim", release_claim)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    (op,) = ops_person.OPERATIONS
    detail = handler_failure_detail(e.value.to_detail(), e.value.status_code, op.idempotent)
    body = classified(detail, e.value.status_code)
    assert (body["code"], body["retryable"]) == ("BACKEND_UNAVAILABLE", False)
    assert body["reason"] == "removal_unfinished"
    assert "/v1/admin/claim_release" in body["message"]
    # What the removal finished before it stopped: the erasure, and no release.
    assert (body["erasure_ids"], body["released"]) == (["e-own"], [])


def test_an_address_only_an_unverified_email_ties_reaches_no_one(steps: _Steps) -> None:
    """Bob's self-signup typed alice's address. Removing bob reaches bob alone: alice's
    provisioned namespace, her grant, her tokens and the memories she wrote stay hers, and
    `erase_rows` erases bob's user id, whose erasure selects nothing by an address nobody
    verified. Fails when any step reads the tie an unverified email makes, which anyone may
    type."""
    out = _remove("bob", erase_rows=True)
    assert out.subject == "bob" and out.subjects == ["bob"]
    assert out.erased_namespaces == out.released == ["bob"]
    assert ("owned_by", ("bob",)) in steps.calls
    assert ("revoke", ("bob",), "human:boss") in steps.calls
    assert [c for c in steps.calls if c[0] == "grants.revoke"] == [("grants.revoke", "bob")]
    assert ("erase_user", "bob") in steps.calls
    # What the user erasure selects by: the address bob's account ties stays out.
    assert asyncio.run(saga_steps.folded_spellings("acme", "bob")) == ["bob"]
    assert ("written_left", "person.remove", "bob", ("bob",)) in steps.calls


def test_an_email_nothing_verifies_names_what_is_stored_under_it(steps: _Steps) -> None:
    """Alice's address names her provisioned namespace and her grant, never bob, whose
    self-signup typed it."""
    out = _remove("alice@acme.example")
    assert out.subject == "alice@acme.example" and out.subjects == ["alice@acme.example"]
    assert out.erased_namespaces == ["personal-alice"]
    assert [c for c in steps.calls if c[0] == "grants.revoke"] == [
        ("grants.revoke", "alice@acme.example")
    ]


def test_a_self_signup_account_is_removed_with_erase_rows(steps: _Steps) -> None:
    """ann signed up with a password and typed ann@acme.example, which no link verified.
    Her removal with `erase_rows` erases her user id: the erasure selects by the spellings
    her account alone holds, which leave the address out. Fails when an unverified email
    refuses `erase_rows`, or the removal reaches the address."""
    steps.accounts.append(
        {"owner_email": "ann", "contact_email": "ann@acme.example", "verified": False}
    )
    steps.owned.append(("ann", "ann"))
    out = _remove("ann", erase_rows=True)
    assert out.subject == "ann" and out.subjects == ["ann"]
    assert out.erased_namespaces == out.released == ["ann"]
    assert out.erasure_ids == ["e-own", "e-rows"]
    assert ("erase_user", "ann") in steps.calls
    assert asyncio.run(saga_steps.folded_spellings("acme", "ann")) == ["ann"]


def test_a_verified_alias_names_the_person_who_holds_it(steps: _Steps) -> None:
    """kim proved kim@old.example as an alias, and a grant was written under the address
    before the proof. The address names kim, so her account, her provisioned namespace, her
    verified email's grants and her org admin row are all reached. Fails when the address is
    taken as a person of its own, whose removal would leave kim's namespaces, tokens and
    grants under kim@acme.example live."""
    steps.aliases = [("kim", "kim@old.example")]
    steps.grants.append("kim@old.example")
    out = _remove("kim@old.example", erase_rows=True)
    assert out.subject == "kim" and out.org_admin_revoked
    assert out.subjects == [*_KIM, "kim@old.example"]
    assert out.erased_namespaces == out.released == _OWN
    assert ("erase_user", "kim") in steps.calls
    revoked = {c[1] for c in steps.calls if c[0] == "grants.revoke"}
    assert revoked == {"kim", "Kim", "KIM@acme.example", "kim@old.example"}


def test_an_email_verified_for_two_accounts_is_refused(steps: _Steps) -> None:
    """A single sign-on account and kim's password account both verified kim@acme.example.
    Either may be the person, so the address is refused before any step, and kim's handle
    still removes her. Fails when the address picks one account and leaves the other's
    tokens, grants and namespaces live."""
    steps.accounts.append(
        {"owner_email": "u-kim-3f2a9c1d", "contact_email": "kim@acme.example", "verified": True}
    )
    with pytest.raises(PreconditionFailedError, match="2 accounts") as e:
        _remove("kim@acme.example")
    assert e.value.extra.get("reason") == "ambiguous_email"
    assert steps.calls == []
    assert _remove("kim").subject == "kim"


def test_the_last_org_admin_is_refused_before_any_step(steps: _Steps) -> None:
    steps.admins = {"kim"}
    with pytest.raises(PreconditionFailedError) as e:
        _remove()
    assert e.value.extra.get("reason") == "last_org_admin"
    assert steps.changes() == []


def test_an_email_names_the_account_and_reaches_its_org_admin_row(steps: _Steps) -> None:
    """A grant written under the person's email before they signed in, and the org admin
    row under their handle: the email names the account, so its row is refused as the last
    one, and once another org admin exists, revoked. Fails when the email is taken as a
    person of its own, whose removal would skip the row and the last-admin check."""
    steps.admins = {"kim"}
    with pytest.raises(PreconditionFailedError):
        _remove("Kim@Acme.example")
    assert steps.changes() == []
    steps.admins = {"kim", "boss"}
    out = _remove("Kim@Acme.example")
    assert out.subject == "kim" and out.org_admin_revoked
    assert ("org_admin.remove", "kim", "human:boss") in steps.calls


def test_every_org_admin_row_of_the_person_is_revoked(steps: _Steps) -> None:
    """Rows under each spelling, and the last-admin check over all of them."""
    steps.admins = {"kim", "kim@acme.example"}
    with pytest.raises(PreconditionFailedError):
        _remove()
    assert steps.changes() == []
    steps.admins = {"kim", "kim@acme.example", "boss"}
    _remove()
    revoked = [c[1] for c in steps.calls if c[0] == "org_admin.remove"]
    assert revoked == ["kim", "kim@acme.example"] and steps.admins == {"boss"}


def test_a_person_with_no_org_admin_row_is_removed_all_the_same(steps: _Steps) -> None:
    steps.admins = {"boss"}
    out = _remove()
    assert not out.org_admin_revoked and "org_admin.remove" not in steps.names()
    assert "revoke" in steps.names()


def test_a_deployment_that_keeps_no_org_admins_skips_the_row(steps, monkeypatch) -> None:
    """Postgres with no router keeps no org admin rows: nothing to refuse or revoke."""
    monkeypatch.setattr(org_admins, "kept", lambda: False)
    steps.admins = {"kim"}
    assert not _remove().org_admin_revoked
    assert steps.changes()[0][0] == "revoke"


@pytest.mark.parametrize("erase_rows", [False, True])
def test_the_answer_and_the_audit_row_carry_each_steps_counts(steps, erase_rows) -> None:
    """One erasure id without `erase_rows`, two with it, each its own receipt; the counts
    of the revocation, the grants and the release in the answer and in the audit row."""
    out = _remove(erase_rows=erase_rows)
    ids = ["e-own", "e-rows"] if erase_rows else ["e-own"]
    assert out.erasure_ids == ids
    assert (out.subject, out.org_admin_revoked) == ("kim", True)
    assert out.subjects == _KIM
    assert (out.sessions, out.tokens, out.grants_revoked) == (4, 2, 3)
    assert out.released == out.erased_namespaces == _OWN
    assert out.shared_owned == ["team-docs"]
    assert ("erase_user" in steps.names()) is erase_rows
    if erase_rows:
        assert ("erase_user", "kim") in steps.calls
    row = person_remove.audit_subject(
        PersonRemoveInput(org="acme", subject="kim", erase_rows=erase_rows),
        out.model_dump(mode="json"),
    )
    assert row == {
        "org": "acme",
        "subject": "kim",
        "erase_rows": erase_rows,
        "dry_run": False,
        "org_admin_revoked": True,
        "sessions": 4,
        "tokens": 2,
        "grants_revoked": 3,
        "released": _OWN,
        "erasure_ids": ids,
    }


@pytest.mark.parametrize("status", ["failed", "in_progress"])
@pytest.mark.parametrize("erasure_id", ["e-own", "e-rows"])
def test_an_erasure_that_did_not_complete_releases_nothing(steps, status, erasure_id) -> None:
    """A saga that failed, or handed what was left to recovery near its deadline, answers
    503 before the release, which would blank the owner and the address the resumed saga
    and the retry read. Fails when the release runs, or the call answers 200."""
    steps.status[erasure_id] = status
    with pytest.raises(BackendUnavailableError) as e:
        _remove(erase_rows=True)
    assert e.value.extra.get("reason") == "erasure_unfinished"
    assert erasure_id in str(e.value) and status in str(e.value)
    assert "release" not in steps.names()
    # The erasures that completed before it, which the message does not name.
    done = ["e-own"] if erasure_id == "e-rows" else []
    assert (e.value.extra["erasure_ids"], e.value.extra["released"]) == (done, [])
    if erasure_id == "e-own":
        assert "erase_user" not in steps.names()


def test_an_erasure_that_fails_before_it_answers_releases_nothing(steps, monkeypatch) -> None:
    """The namespace erasure fails before it answers: the 503 names the namespaces and
    asks to send the removal again, which kim's tie, intact before the release, still
    reaches. Fails when the store's error is answered as it is, or the release runs."""

    async def erase_namespaces(org: str, names: list[str], **kw: Any) -> Any:
        raise RuntimeError("the checkpoint write failed")

    monkeypatch.setattr(namespace_purge, "erase_namespaces", erase_namespaces)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message == (
        "the erasure of 'personal-kim', 'kim' failed before it answered, so the release after "
        "it did not run: send the removal again"
    )
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert "release" not in steps.names()


def test_an_erasure_that_fails_keeps_its_operation_and_outcome(steps, monkeypatch, caplog) -> None:
    """The erasure fails on a store that may have taken its write: the 503 keeps the
    cause's `operation`, `outcome_unknown` and wait beside the removal's own reason, and the
    log keeps the cause's reason. Fails when it drops them, which leaves a client no way to
    tell the outcome is unknown."""

    async def erase_namespaces(org: str, names: list[str], **kw: Any) -> Any:
        raise BackendUnavailableError(
            "the registry write was cut off",
            operation="code_repos",
            outcome_unknown=True,
            retry_after_s=5,
            reason="registry_unconfirmed",
        )

    monkeypatch.setattr(namespace_purge, "erase_namespaces", erase_namespaces)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    detail = e.value.to_detail()
    assert detail["operation"] == "code_repos" and detail["outcome_unknown"] is True
    assert detail["retry_after_s"] == 5 and detail["reason"] == "removal_unfinished"
    assert any("registry_unconfirmed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("failure", "kept"),
    [
        (RuntimeError("the driver lost its connection"), ("", False, 1)),
        (
            BackendUnavailableError(
                "ClickHouse is unavailable; check /v1/health and the server logs, then "
                "restart it with `loom up`.",
                operation="insert",
                outcome_unknown=True,
                retry_after_s=5,
            ),
            ("insert", True, 5),
        ),
        (OverloadedError("every pooled connection was busy", retry_after_s=30), ("", False, 30)),
        (PreconditionFailedError("release the accounts first", reason="too_many_spellings"), None),
    ],
    ids=["driver error", "store outage", "overloaded", "refusal"],
)
def test_a_user_erasure_that_fails_names_what_finished(steps, monkeypatch, failure, kept) -> None:
    """The `erase_rows` erasure fails before it answers, after the erasure of kim's own
    namespaces completed: nothing is released and the error names `e-own`. A driver error
    or a store's 503 answers 503 asking for the removal again, with the cause's
    `operation`, `outcome_unknown` and wait, as the namespace erasure's does; a refusal goes
    out as it is, since its words name its own remedy. Fails when the driver error goes out
    as a 500, the store's 503 as it is, asking to restart the server, or the refusal's words
    are replaced by a resend that meets it again."""

    async def erase_user(org: str, user_id: str, *, requester: str) -> Any:
        raise failure

    monkeypatch.setattr(erasure, "erase_user", erase_user)
    with pytest.raises(LoomServerError) as e:
        _remove(erase_rows=True)
    if kept is None:
        assert e.value is failure
    else:
        assert e.value.message == (
            "the erasure of what was filed under 'kim' as an end user failed before it "
            "answered, so the release after it did not run: send the removal again"
        )
        detail = e.value.to_detail()
        assert (detail["code"], detail["reason"]) == ("BACKEND_UNAVAILABLE", "removal_unfinished")
        assert (detail["operation"], detail["outcome_unknown"], detail["retry_after_s"]) == kept
    assert (e.value.extra["erasure_ids"], e.value.extra["released"]) == (["e-own"], [])
    assert "release" not in steps.names()


def test_a_dry_run_answers_what_it_would_do_and_changes_nothing(steps: _Steps) -> None:
    """The dashboard's confirmation lists the namespaces before anything is erased."""
    out = _remove(dry_run=True)
    assert steps.changes() == [] and steps.names().count("owned_by") == 1
    assert out.erased_namespaces == _OWN and out.shared_owned == ["team-docs"]
    assert out.subjects == _KIM and out.org_admin_revoked
    assert (out.sessions, out.tokens, out.grants_revoked) == (0, 0, 0)
    assert out.released == [] and out.erasure_ids == []
    assert out.memories_written_left == [MemoriesWrittenLeft(namespace="team-docs", memories=3)]
    steps.admins = {"kim"}
    with pytest.raises(PreconditionFailedError):
        _remove(dry_run=True)


@pytest.mark.parametrize(
    ("unread", "wait"),
    [
        (None, 1),
        (ClassificationUnavailable("the repository registry could not be read"), 1),
        (OverloadedError("every pooled connection was busy", retry_after_s=5), 5),
    ],
    ids=["undecided", "repository registry", "overloaded"],
)
def test_a_dry_run_whose_read_check_fails_answers_as_a_read(
    steps, monkeypatch, unread, wait
) -> None:
    """A dry run changed nothing, so a read check that could not be read answers a 503 a
    client may resend, with no reason, no removal to send again and the wait a busy pool
    asks for. Fails when it carries `removal_unfinished` or asks to send the removal again,
    which the dashboard shows before any removal was sent, or when it asks a client to
    resend into a busy pool after 1 s."""

    async def undecided(gate: Any, ns: str) -> bool | None:
        if unread is not None:
            raise unread
        return None

    monkeypatch.setattr(person_remove, "org_wide_read_shows", undecided)
    with pytest.raises(BackendUnavailableError) as e:
        _remove(dry_run=True)
    assert "again" not in e.value.message
    assert "reason" not in e.value.extra and e.value.extra["retryable"] is True
    assert e.value.extra["retry_after_s"] == wait
    assert steps.changes() == []


def test_a_dry_run_of_a_restricted_namespace_asks_for_a_grant_alone(steps) -> None:
    """Fails when the dry run's 403 asks to send a removal that was never sent."""
    steps.hidden = {"personal-kim"}
    with pytest.raises(AuthInsufficientError, match="personal-kim") as e:
        _remove(dry_run=True)
    assert e.value.message.endswith("grant yourself access to it first")


@pytest.mark.parametrize("erase_rows", [False, True])
def test_memories_written_left_names_the_shared_namespaces(steps, erase_rows) -> None:
    """Read whatever `erase_rows` says, after the erasures, under the person's verified
    spellings: the shared namespaces where rows the person filed under another user id
    remain, never one of their own just erased."""
    out = _remove(erase_rows=erase_rows)
    assert out.memories_written_left == [MemoriesWrittenLeft(namespace="team-docs", memories=3)]
    assert not out.memories_written_left_truncated
    names = steps.names()
    assert names.index("written_left") > names.index("erase_namespaces")
    if erase_rows:
        assert names.index("written_left") > names.index("erase_user")
    assert ("written_left", "person.remove", "kim", tuple(_KIM)) in steps.calls


def test_a_person_with_no_own_namespace_starts_no_namespace_erasure(steps, monkeypatch) -> None:
    async def nothing(org: str, owners: list[str], **_: Any) -> list[tuple[str, str]]:
        return [("team-docs", "kim")]

    monkeypatch.setattr(namespaces_repo, "owned_by", nothing)
    out = _remove()
    assert out.erasure_ids == [] and out.released == [] and out.erased_namespaces == []
    assert out.shared_owned == ["team-docs"]


def test_a_single_sign_on_account_erases_the_namespace_it_owns_as_itself(steps) -> None:
    """Single sign-on writes the account's `u-…` name as its owner, with the email as its
    contact (`jit.provision_account`)."""
    sso = "u-kim-3f2a9c1d"
    steps.accounts = [{"owner_email": sso, "contact_email": "kim@acme.example", "verified": True}]
    steps.owned = [(sso, sso), ("personal-kim", "kim@acme.example"), ("team-docs", sso)]
    out = _remove(sso)
    assert out.subjects == [sso, "kim@acme.example"]
    assert out.erased_namespaces == ["personal-kim", sso]
    assert out.shared_owned == ["team-docs"]


def test_a_restricted_own_namespace_the_caller_cannot_read_refuses_first(steps) -> None:
    steps.hidden = {"personal-kim"}
    with pytest.raises(AuthInsufficientError, match="personal-kim") as e:
        _remove()
    assert e.value.message.endswith(
        "grant yourself access to it first, then send the removal again"
    )
    assert steps.changes() == []


def test_a_read_check_that_fails_first_refuses_before_any_step(steps, monkeypatch) -> None:
    """Whether the caller reads kim's own namespace could not be read: 503 with the reason
    of the removal's own 503s, before any step. Fails when it carries no reason, which shows
    it in the dashboard as a store's failure that may have saved something."""

    async def undecided(gate: Any, ns: str) -> bool | None:
        return None

    monkeypatch.setattr(person_remove, "org_wide_read_shows", undecided)
    with pytest.raises(BackendUnavailableError) as e:
        _remove()
    assert e.value.message == (
        "whether this caller reads 'personal-kim' could not be read; send the removal again"
    )
    assert e.value.extra.get("reason") == "removal_unfinished"
    assert steps.changes() == []


def test_a_trusted_caller_is_refused_before_any_step(steps, monkeypatch) -> None:
    """Its token acts in every org, which a revocation in one org would refuse in all: 403
    whether or not the name holds anything in the org."""
    monkeypatch.setattr(
        type(settings), "trusted_callers_set", property(lambda self: {"Kim", "gateway"})
    )
    for name in ("kim", "Gateway"):
        with pytest.raises(AuthInsufficientError, match="trusted caller"):
            _remove(name)
    assert steps.changes() == []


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
        asyncio.run(person_remove.handle_remove(PersonRemoveInput(org="acme", subject="kim")))
    assert steps.calls == []


@pytest.mark.parametrize(
    ("subject", "said"),
    [
        ("sa:acme-ci", "service account"),
        ("user:kim", "end user"),
        ("platform:ops", "names no person"),
        ("everyone", "names no person"),
        ("group:eng", "names no person"),
    ],
)
def test_a_subject_no_person_spells_is_refused(steps, subject, said) -> None:
    for sent in (subject, subject.upper()):
        with pytest.raises(ValidationError, match=said):
            _remove(sent)
    assert steps.calls == []


def test_a_service_account_named_in_capitals_is_refused(steps) -> None:
    """acme granted globex's `sa:globex-ci` a role, and the grant read matches it in any
    case. A revocation of an `sa:` name holds in every org, so it is refused however it is
    spelled. Fails when `SA:globex-ci` reaches the stored grant and revokes the bot in
    every org."""
    steps.grants.append("sa:globex-ci")
    for name in ("sa:globex-ci", "SA:globex-ci", "Sa:Globex-CI"):
        with pytest.raises(ValidationError, match="service account"):
            _remove(name)
    assert steps.calls == []


def test_a_name_that_resolves_to_a_service_account_is_refused(steps) -> None:
    """An address verified for an account whose handle is an `sa:` name: refused on what
    the address resolves to, not only on what was sent. Fails when the check reads the
    input alone."""
    steps.accounts.append(
        {"owner_email": "sa:acme-ci", "contact_email": "ci@acme.example", "verified": True}
    )
    with pytest.raises(ValidationError, match="'sa:acme-ci'"):
        _remove("ci@acme.example")
    assert steps.calls == []


def test_a_name_nobody_in_the_org_holds_answers_404(steps) -> None:
    with pytest.raises(NotFoundError):
        _remove("zed")
    assert steps.calls == []


def test_scim_revokes_the_grants_of_each_verified_spelling_in_any_case(steps) -> None:
    """What SCIM's delete binds (`account_lifecycle.bind_grants`): grants alone, under each
    spelling a verified email ties, in any case, and no org admin row."""
    revoked = asyncio.run(person_remove.revoke_grants("acme", "kim", by="scim"))
    assert revoked == 3
    assert steps.calls == [
        ("grants.revoke", "KIM@acme.example"),
        ("grants.revoke", "Kim"),
        ("grants.revoke", "kim"),
    ]
