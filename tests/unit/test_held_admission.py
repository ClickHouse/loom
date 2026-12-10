"""The admission of a held write (`server.memory.app.held_admission`): what it records
for each answer of its checks and of the write path it runs again. The store is faked;
tests/integration/test_pg_held_admission.py runs it against the authority."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from fastapi import HTTPException

from server.auth import fail_closed
from server.auth.jwt import AuthInfo, AuthUnavailable, RevocationUnavailable, TokenError
from server.core import instances
from server.core.ch import sequential_reads_var
from server.core.errors import EmbedderUnreachableError
from server.core.pg import PostgresUnavailableError
from server.core.secrets_at_rest import seal
from server.memory.api.models_crud import MemorySetOutput, MemoryUpdateByIdOutput
from server.memory.app import held_admission as ha
from server.memory.store import pg_held_admission, pg_publish
from server.memory.store.pg_held import SIGNING_PURPOSE
from server.memory.store.pg_held_admission import HeldLost, HeldNotAdmitted, Ticket
from server.operations.base import Role
from server.settings import settings


def _auth(**over: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": "sa:writer",
        "org": "o",
        "namespaces": ("n",),
        "roles": (Role.WRITER,),
        "is_service_account": True,
        "issued_at": 1,
        **over,
    }
    return AuthInfo(**fields)


def _principal(auth: AuthInfo) -> dict[str, Any]:
    """The claims as a hold stores them (`held_writes.claims_of`), through JSON."""
    from server.memory.app.held_writes import claims_of

    return json.loads(json.dumps(claims_of(auth)))


_PRINCIPAL = _principal(_auth())


def _ticket(**over: Any) -> Ticket:
    fields: dict[str, Any] = {
        "org": "o",
        "held_id": "00000000-0000-0000-0000-000000000001",
        "key": ("o", "n", "a", "-", "-", "k"),
        "operation": "memory.set",
        "request": {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", "value": "v"},
        "principal": _PRINCIPAL,
        "memory_id": None,
        "held_at": datetime(2030, 1, 1, tzinfo=UTC),
        "lease_token": 1,
        **over,
    }
    return Ticket(**fields)


@pytest.fixture(autouse=True)
def fresh_grants(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The grant cache entries the claims check drops before it reads the grants; auth
    not required, so no signing key is judged unless a test asks for it."""
    dropped: list[Any] = []
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: False)

    async def _spellings(_org: str, subject: str) -> list[str]:
        return [subject]

    real = ha.grant_cache.invalidate

    def _invalidate(org: str, subjects: Any = None, *, kind: str = "grants") -> None:
        dropped.append((org, [s for s in subjects if s] if subjects is not None else kind))
        real(org, subjects, kind=kind)

    async def _provisioned(_auth: Any) -> bool:
        return False

    monkeypatch.setattr(ha.aliases, "verified_spellings", _spellings)
    monkeypatch.setattr(ha.grant_cache, "invalidate", _invalidate)
    monkeypatch.setattr(ha.scim, "refuses_auth", _provisioned)
    return dropped


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The store's answers, set by each test, and the verdicts settled."""
    state: dict[str, Any] = {
        "prejudge": None,
        "settled": [],
        "released": [],
        "write": None,
        "commit": False,
    }

    async def _prejudge(_t: Ticket) -> Any:
        if isinstance(state["prejudge"], Exception):
            raise state["prejudge"]
        return state["prejudge"]

    async def _settle(
        _t: Ticket,
        verdict: str,
        *,
        detail: str = "",
        failed: str = "",
        revision: dict[str, Any] | None = None,
    ) -> str | None:
        state["settled"].append((verdict, detail or failed))
        state["revision"] = revision
        return None if verdict in ("defer", "skip") else verdict

    async def _write(input: Any) -> MemorySetOutput:
        if state["commit"]:
            # What the commit to the held write's key does when it records it.
            pg_held_admission.committed_verdict()
        if state["write"] is not None:
            raise state["write"]
        return MemorySetOutput(version=7, memory_id="m-merged")

    async def _refusal(_auth: Any, _t: Ticket) -> str | None:
        return state.get("refusal")

    async def _release(left: list[Ticket]) -> None:
        state["released"].append([t.held_id for t in left])

    monkeypatch.setattr(pg_held_admission, "prejudge", _prejudge)
    monkeypatch.setattr(pg_held_admission, "settle", _settle)
    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _write)

    async def _update(input: Any) -> MemoryUpdateByIdOutput:
        await _write(input)
        return MemoryUpdateByIdOutput(updated=state.get("updated", True))

    monkeypatch.setattr("server.memory.app.update.handle_memory_update_by_id", _update)
    monkeypatch.setattr(ha, "_claims_refusal", _refusal)
    monkeypatch.setattr(pg_held_admission, "release", _release)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "expected", "settled"),
    [
        # What decides it before the write path is recorded as it was read.
        ({"prejudge": "superseded"}, "superseded", [("superseded", "")]),
        ({"prejudge": "skip"}, None, [("skip", "")]),
        ({"prejudge": HeldLost()}, None, []),
        # The stored claims no longer write it.
        ({"refusal": "AUTH_REVOKED"}, "refused", [("refused", "AUTH_REVOKED")]),
        # The write path answers.
        ({"commit": True}, "committed", []),
        # A step after the commit that recorded the verdict fails: the verdict stands.
        ({"commit": True, "write": EmbedderUnreachableError("down")}, "committed", []),
        ({"commit": True, "write": RuntimeError("bug")}, "committed", []),
        ({}, "merged", [("merged", "")]),
        ({"write": HeldLost()}, None, []),
        ({"write": HeldNotAdmitted("superseded")}, "superseded", [("superseded", "")]),
        ({"write": EmbedderUnreachableError("down")}, None, [("defer", "")]),
        (
            {"write": HTTPException(409, {"code": "PINNED_CONFLICT"})},
            "refused",
            [("refused", "PINNED_CONFLICT")],
        ),
        ({"write": PostgresUnavailableError("down")}, None, [("defer", "")]),
        # A store the write path reads not answering waits, as for its embedder.
        ({"write": ConnectionResetError("reset")}, None, [("defer", "")]),
        ({"write": TimeoutError()}, None, [("defer", "")]),
        # A ClickHouse state that clears by itself.
        (
            {"write": DatabaseError("Code: 202. Too many simultaneous queries")},
            None,
            [("defer", "")],
        ),
        # ClickHouse ending a statement at its time limit, as a client timeout does.
        ({"write": DatabaseError("Code: 159. Timeout exceeded")}, None, [("defer", "")]),
        (
            {"write": DatabaseError("Code: 160. Estimated query execution time")},
            None,
            [("defer", "")],
        ),
        # A failure no wait clears counts an attempt.
        ({"write": RuntimeError("bug")}, None, [("defer", "ADMISSION_FAILED")]),
        ({"write": HTTPException(500, {"code": "INTERNAL"})}, None, [("defer", "INTERNAL")]),
        # A 4xx with no code is refused as such.
        ({"write": HTTPException(400, "bad")}, "refused", [("refused", "REFUSED")]),
        # Answers an outage, contention, a setting or an operator clears wait.
        ({"write": HTTPException(503, {"code": "X"})}, None, [("defer", "")]),
        ({"write": HTTPException(429, {"code": "RATE_LIMITED"})}, None, [("defer", "")]),
        ({"write": HTTPException(403, {"code": "MODEL_CALL_REFUSED"})}, None, [("defer", "")]),
        ({"write": HTTPException(403, {"code": "MODEL_CALLS_DISABLED"})}, None, [("defer", "")]),
        ({"write": HTTPException(503, {"code": "NO_CELL"})}, None, [("defer", "")]),
        # A setting's 4xx (a cell's tenancy refusal) waits for the setting.
        ({"write": HTTPException(409, {"code": "TENANCY_REFUSED"})}, None, [("defer", "")]),
        (
            {"write": HTTPException(422, {"code": "BLACKLISTED"})},
            "refused",
            [("refused", "BLACKLISTED")],
        ),
    ],
)
async def test_each_answer_records_its_verdict(
    store: dict[str, Any], given: dict[str, Any], expected: str | None, settled: list[Any]
) -> None:
    store.update(given)
    assert await ha.admit(_ticket()) == expected
    assert store["settled"] == settled


@pytest.mark.asyncio
async def test_a_claims_check_that_cannot_be_read_defers(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _unread(_auth: Any, _t: Ticket) -> str | None:
        raise RevocationUnavailable("not loaded")

    monkeypatch.setattr(ha, "_claims_refusal", _unread)
    assert await ha.admit(_ticket()) is None
    assert store["settled"] == [("defer", "")]


@pytest.mark.asyncio
async def test_the_write_runs_under_the_stored_claims_and_its_ticket(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import current_auth

    seen: dict[str, Any] = {}

    async def _write(input: Any) -> None:
        seen["auth"], seen["ticket"], seen["input"] = (
            current_auth(),
            pg_held_admission.unrecorded_ticket(),
            input,
        )

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _write)
    t = _ticket()
    await ha.admit(t)
    assert seen["auth"].subject == "sa:writer" and seen["auth"].signing_authority is None
    assert seen["ticket"] is t
    assert (seen["input"].memory_key, seen["input"].value) == ("k", "v")
    assert pg_held_admission.unrecorded_ticket() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_a_merge_reinforces_its_peer_only_once_merged_is_recorded(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    from server.memory.app import conflicts

    events: list[str] = []

    async def _write(input: Any) -> MemorySetOutput:
        pg_held_admission.owe_reinforcement("m-peer")  # what the merge verdict does
        return MemorySetOutput(version=0, memory_id="m-peer")

    async def _settle(_t: Ticket, verdict: str, **_kw: Any) -> str | None:
        events.append(f"settle {verdict}")
        return verdict if recorded else None  # None: the lease was lost, nothing recorded

    async def _reinforce(ident: Any, peer: str, *, ch: Any, cfg: Any = None) -> None:
        events.append(f"reinforce {peer} in {ident.namespace}")

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _write)
    monkeypatch.setattr(pg_held_admission, "settle", _settle)
    monkeypatch.setattr(conflicts, "auto_reinforce_peer", _reinforce)
    verdict = await asyncio.create_task(ha._admit_within(_ticket(), 10))
    assert verdict == ("merged" if recorded else None)
    assert events == ["settle merged", "reinforce m-peer in n"][: 2 if recorded else 1]


@pytest.mark.asyncio
async def test_a_slow_reinforcement_leaves_the_merge_counted(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The evidence bump runs after the admission's time limit: a merge whose bump outlasts
    it still counts as merged, not as a write left waiting."""
    from server.memory.app import conflicts

    async def _write(input: Any) -> MemorySetOutput:
        pg_held_admission.owe_reinforcement("m-peer")
        return MemorySetOutput(version=0, memory_id="m-peer")

    async def _settle(_t: Ticket, verdict: str, **_kw: Any) -> str | None:
        return verdict

    async def _reinforce(*_args: Any, **_kw: Any) -> None:
        await asyncio.sleep(0.2)

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _write)
    monkeypatch.setattr(pg_held_admission, "settle", _settle)
    monkeypatch.setattr(conflicts, "auto_reinforce_peer", _reinforce)
    verdict = await asyncio.create_task(ha._admit_within(_ticket(), 0.1))
    assert verdict == "merged"


@pytest.mark.asyncio
async def test_a_batch_admits_each_in_its_own_context(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import current_auth

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        return [_ticket(), _ticket(held_id="00000000-0000-0000-0000-000000000002")]

    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    counts = await ha.admit_batch(10, 60, 30)
    assert counts == {"merged": 2}
    assert current_auth() is None  # the claims it bound ended with each admission


@pytest.mark.asyncio
async def test_a_batch_leases_and_admits_nothing_of_an_org_that_is_not_active(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        asked.append(refused)
        return [_ticket()]  # suspended after the read

    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    monkeypatch.setattr(ha.org_registry, "takes_work", lambda org, refused: org not in refused)
    monkeypatch.setattr(ha.org_registry, "work_refused", AsyncMock(return_value=["o"]))
    assert await ha.admit_batch(10, 60, 30) == {"waiting": 1}
    assert asked == [["o"]] and store["settled"] == [] and store["released"] == []
    # The cell gate shut: nothing is leased.
    monkeypatch.setattr(ha.org_registry, "work_refused", AsyncMock(return_value=None))
    assert await ha.admit_batch(10, 60, 30) == {}
    assert asked == [["o"]]


@pytest.mark.asyncio
async def test_a_batch_starts_no_admission_past_its_budget_and_reads_org_grants_once(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fresh_grants: list[Any]
) -> None:
    now = [0.0]
    monkeypatch.setattr(ha, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def _slow(_input: Any) -> MemorySetOutput:
        now[0] += 6.0  # one admission takes 6 s
        return MemorySetOutput(version=7, memory_id="m-merged")

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        return [_ticket(held_id=f"00000000-0000-0000-0000-00000000000{i}") for i in (1, 2, 3)]

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _slow)
    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    # The first starts at 0 s; at 6 s the second would start past the 5 s budget, as would
    # the third.
    assert await ha.admit_batch(10, 60, 5) == {"merged": 1, "waiting": 2}
    assert store["settled"] == [("merged", "")]
    assert store["released"] == [[f"00000000-0000-0000-0000-00000000000{i}" for i in (2, 3)]]
    groups, collections = ha.grant_cache.GROUPS, ha.grant_cache.COLLECTIONS
    assert fresh_grants[:2] == [("o", groups), ("o", collections)]
    assert groups not in [kind for _org, kind in fresh_grants[2:]]


@pytest.mark.asyncio
async def test_a_merge_records_what_it_merged_into(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await ha.admit(_ticket()) == "merged"
    assert store["revision"] == {"memory_id": "m-merged", "version": 0}
    request = {"org": "o", "memory_id": "m-1", "value": "same"}
    assert await ha.admit(_ticket(operation="memory.update_by_id", request=request)) == "merged"
    assert store["revision"] == {"memory_id": "m-1", "version": 0}


@pytest.mark.asyncio
async def test_an_update_the_write_path_did_not_apply_waits_and_counts_an_attempt(
    store: dict[str, Any],
) -> None:
    """An update answered `updated: false` (its memory not found in one namespace the
    claims write) wrote nothing, so it is no merge."""
    store["updated"] = False
    request = {"org": "o", "memory_id": "m-1", "value": "new"}
    assert await ha.admit(_ticket(operation="memory.update_by_id", request=request)) is None
    assert store["settled"] == [("defer", "RESOURCE_NOT_FOUND")]


@pytest.mark.asyncio
async def test_a_failed_read_the_claims_check_noted_is_not_the_updates(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _noted(_auth: Any, _t: Ticket) -> None:
        fail_closed.note_unreadable()  # a grant read that failed, then another passed

    monkeypatch.setattr(ha, "_claims_refusal", _noted)
    store["updated"] = False
    request = {"org": "o", "memory_id": "m-1", "value": "new"}
    assert await ha.admit(_ticket(operation="memory.update_by_id", request=request)) is None
    assert store["settled"] == [("defer", "RESOURCE_NOT_FOUND")]


@pytest.mark.asyncio
async def test_an_update_whose_memorys_grants_could_not_be_read_waits_with_no_attempt(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _unread(input: Any) -> MemoryUpdateByIdOutput:
        fail_closed.note_unreadable()
        return MemoryUpdateByIdOutput(updated=False)

    monkeypatch.setattr("server.memory.app.update.handle_memory_update_by_id", _unread)
    request = {"org": "o", "memory_id": "m-1", "value": "new"}
    assert await ha.admit(_ticket(operation="memory.update_by_id", request=request)) is None
    assert store["settled"] == [("defer", "")]


@pytest.mark.asyncio
async def test_claims_held_with_auth_off_are_refused_once_auth_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    assert await ha._claims_refusal(None, _ticket()) == "AUTH_REQUIRED"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: False)
    assert await ha._claims_refusal(None, _ticket()) is None


def test_claims_this_build_does_not_read_back_as_written_are_unreadable() -> None:
    assert ha._claims(_ticket(principal={})) is None
    fewer = {k: v for k, v in _PRINCIPAL.items() if k != "parent_subjects"}
    wider = {"issuer": "i", "kid": "k", "algorithm": "HS256", "fingerprint": "f", "more": 1}
    unreadable = [
        {"subject": 1},
        # A key identity stored in the clear, or sealed in another shape.
        {**_PRINCIPAL, "signing_authority": {"issuer": "i", "kid": "k"}},
        {
            **_PRINCIPAL,
            "signing_authority": seal(SIGNING_PURPOSE, json.dumps({"issuer": "i", "kid": "k"})),
        },
        # A field or a value this build does not know.
        {**_PRINCIPAL, "a_newer_restriction": ["n"]},
        {**_PRINCIPAL, "signing_authority": seal(SIGNING_PURPOSE, json.dumps(wider))},
        # A key identity that opens to text that is not JSON.
        {**_PRINCIPAL, "signing_authority": seal(SIGNING_PURPOSE, "not json")},
        {**_PRINCIPAL, "roles": [999]},
        # A string claim's value this build does not know: a read scope, a traffic class, or
        # a role on the write's namespace.
        {**_PRINCIPAL, "read_scope": "own_agent"},
        {**_PRINCIPAL, "traffic_class": "a_newer_class"},
        {**_PRINCIPAL, "ns_roles": [["n", "contributor"]]},
    ]
    for principal in unreadable:
        with pytest.raises(ha.Unreadable):
            ha._claims(_ticket(principal=principal))
    claims = ha._claims(_ticket())
    assert claims is not None and claims.namespaces == ("n",)
    # A claim held before a build added it reads as a token without it would.
    claims = ha._claims(_ticket(principal=fewer))
    assert claims is not None and claims.parent_subjects == _auth().parent_subjects
    # A role this build knows, one that grants nothing on a namespace included, or an
    # unknown one on another namespace, is judged.
    for ns_roles in ([["n", "Writer"]], [["n", "org_admin"]], [["other", "contributor"]]):
        assert ha._claims(_ticket(principal={**_PRINCIPAL, "ns_roles": ns_roles})) is not None
    for read_scope in ("", "own_user"):
        assert ha._claims(_ticket(principal={**_PRINCIPAL, "read_scope": read_scope}))
    assert ha._claims(_ticket(principal={**_PRINCIPAL, "traffic_class": "bench"}))


def test_the_signing_key_identity_is_read_back_unsealed() -> None:
    from server.auth.jwt import SigningAuthority

    signing = SigningAuthority("issuer", "kid", "HS256", "fp")
    claims = ha._claims(_ticket(principal=_principal(_auth(signing_authority=signing))))
    assert claims is not None and claims.signing_authority == signing
    # One the root secret no longer opens reads as none, which auth required refuses.
    gone = {**_PRINCIPAL, "signing_authority": "not-a-sealed-value"}
    claims = ha._claims(_ticket(principal=gone))
    assert claims is not None
    assert claims.signing_authority is None


def _not_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no(*_: Any, **__: Any) -> Any:
        return False

    monkeypatch.setattr(ha, "_check_not_revoked", lambda _token: None)
    monkeypatch.setattr(ha.revocation, "claims_revoked", _no)
    monkeypatch.setattr(ha.authz, "check_acted_for", _no)
    monkeypatch.setattr(ha.member_writes, "authorize_op", _no)


def _end_user(**over: Any) -> AuthInfo:
    return _auth(
        subject="user:u1",
        namespaces=(),
        roles=(Role.VIEWER,),
        is_service_account=False,
        impersonated_by="https://issuer.example",
        read_scope="own_user",
        read_user_id="u1",
        **over,
    )


@pytest.mark.asyncio
async def test_an_end_users_claims_are_judged_by_their_issuer_not_the_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings.catalog import EndUserIssuer

    _not_revoked(monkeypatch)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    issuers = {"https://issuer.example": EndUserIssuer(orgs=("o",))}
    monkeypatch.setattr(type(settings), "end_user_issuers", lambda _self: issuers)
    # No keyring identity: an end user's token is signed by its issuer's keys.
    assert await ha._claims_refusal(_end_user(), _ticket()) is None
    # An issuer that no longer signs for the org, or is gone, refuses.
    issuers["https://issuer.example"] = EndUserIssuer(orgs=("other",))
    assert await ha._claims_refusal(_end_user(), _ticket()) == "AUTH_REVOKED"
    issuers.clear()
    assert await ha._claims_refusal(_end_user(), _ticket()) == "AUTH_REVOKED"


@pytest.mark.asyncio
async def test_a_write_made_on_behalf_of_a_user_is_refused_once_its_caller_is_not_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _not_revoked(monkeypatch)
    acting = _auth(subject="alice", impersonated_by="sa:gateway")
    monkeypatch.setattr(settings, "trusted_callers", "sa:gateway")
    assert await ha._claims_refusal(acting, _ticket()) is None
    monkeypatch.setattr(settings, "trusted_callers", "sa:other")
    assert await ha._claims_refusal(acting, _ticket()) == "AUTH_REVOKED"


@pytest.mark.asyncio
async def test_an_end_users_token_is_revoked_by_its_org_scoped_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []

    async def _cutoffs(keys: list[str]) -> dict[str, int | None]:
        asked.append(keys)
        return {"o/user:u1": None} if "o/user:u1" in keys else {}

    monkeypatch.setattr(ha.revocation, "cutoffs", _cutoffs)
    assert await ha.revocation.claims_revoked(_end_user())
    assert "user:u1" not in asked[0]
    assert ha.revocation.claims_token(_end_user())["sub"] == "o/user:u1"


@pytest.mark.asyncio
async def test_a_source_registration_approval_of_an_end_user_is_revoked_by_that_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source registration's approval shares the check: an end user's approval is
    revoked by the org-scoped subject the verifier checks, not the bare one."""
    from server.auth import source_registration as reg

    async def _cutoffs(keys: list[str]) -> dict[str, int | None]:
        return {"o/user:u1": None} if "o/user:u1" in keys else {}

    monkeypatch.setattr(reg, "_check_not_revoked", lambda _token: None)
    monkeypatch.setattr(reg.revocation, "cutoffs", _cutoffs)
    scope = reg.Scope("o", "n", "source", "generation", "0" * 64)
    with pytest.raises(reg.Refused):
        await reg.Approval(scope, "registrant", _end_user())._revocations()


@pytest.mark.asyncio
async def test_a_source_registration_approval_whose_org_admin_role_was_removed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An approval carrying org_admin is refused once org.update removed the registrant's
    role after its token was issued: by current storage, and by the verifier's snapshot."""
    from server.auth import source_registration as reg

    key = reg.revocation.org_admin_key("o", "sa:writer")

    async def _cutoffs(keys: list[str]) -> dict[str, int | None]:
        return {key: 2} if key in keys else {}

    async def _none(keys: list[str]) -> dict[str, int | None]:
        return {}

    scope = reg.Scope("o", "n", "source", "generation", "0" * 64)
    approval = reg.Approval(scope, "registrant", _auth(roles=(Role.ORG_ADMIN,)))
    monkeypatch.setattr(reg, "_check_not_revoked", lambda _token: None)
    monkeypatch.setattr(reg.revocation, "cutoffs", _cutoffs)
    with pytest.raises(reg.Refused):
        await approval._revocations()
    monkeypatch.setattr(reg.revocation, "cutoffs", _none)
    monkeypatch.setattr(
        reg.revocation, "is_revoked", lambda jti, *, issued_at=None: jti == key and issued_at == 1
    )
    with pytest.raises(TokenError):
        await approval._revocations()
    # Without org_admin, neither removal reaches it.
    monkeypatch.setattr(reg.revocation, "cutoffs", _cutoffs)
    await reg.Approval(scope, "registrant", _auth())._revocations()


@pytest.mark.asyncio
async def test_a_person_no_longer_provisioned_is_refused_and_unread_provisioning_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import login

    _not_revoked(monkeypatch)
    answer: dict[str, Any] = {"refuses": True}

    async def _refuses(_auth: Any) -> bool:
        if isinstance(answer["refuses"], Exception):
            raise answer["refuses"]
        return bool(answer["refuses"])

    monkeypatch.setattr(ha.scim, "refuses_auth", _refuses)
    assert await ha._claims_refusal(_auth(), _ticket()) == "AUTH_REVOKED"
    answer["refuses"] = login.SignInUnavailable("not read yet")
    with pytest.raises(ha.AuthUnavailable):
        await ha._claims_refusal(_auth(), _ticket())


@pytest.mark.asyncio
async def test_a_claims_check_that_fails_counts_an_attempt(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(_auth: Any, _t: Ticket) -> str | None:
        raise RuntimeError("a bug in the check")

    monkeypatch.setattr(ha, "_claims_refusal", _broken)
    assert await ha.admit(_ticket()) is None
    assert store["settled"] == [("defer", "ADMISSION_FAILED")]


def _unjudged(monkeypatch: pytest.MonkeyPatch) -> None:
    """No check or replay runs."""

    async def _unexpected(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("judged without what this build does not read")

    for name in ("_claims_refusal", "_replay"):
        monkeypatch.setattr(ha, name, _unexpected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "principal",
    [{"subject": 1}, {**_PRINCIPAL, "a_newer_restriction": ["n"]}, {**_PRINCIPAL, "roles": [999]}],
)
async def test_claims_this_build_does_not_read_wait_with_no_attempt(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, principal: dict[str, Any]
) -> None:
    """The build that held the write read its claims: claims this one does not read back
    (a newer build's field or value) are never refused, checked or replayed without what
    it would drop; the write waits for a build that reads them."""
    _unjudged(monkeypatch)
    assert await ha.admit(_ticket(principal=principal)) is None
    assert store["settled"] == [("defer", "")]


@pytest.mark.asyncio
async def test_a_token_whose_signing_key_was_retired_since_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.jwt import SigningAuthority

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(ha.keyring, "loaded", lambda: True)
    monkeypatch.setattr(ha.keyring, "stale", lambda: False)
    current = {"yes": False}
    monkeypatch.setattr(SigningAuthority, "current", lambda _self: current["yes"])
    signed = _auth(signing_authority=SigningAuthority("issuer", "kid", "HS256", "fp"))
    assert await ha._claims_refusal(signed, _ticket()) == "AUTH_REVOKED"
    assert await ha._claims_refusal(_auth(), _ticket()) == "AUTH_REVOKED"
    current["yes"] = True
    monkeypatch.setattr(ha, "_check_not_revoked", lambda _token: None)

    async def _no(*_: Any, **__: Any) -> Any:
        return False

    monkeypatch.setattr(ha.revocation, "claims_revoked", _no)
    monkeypatch.setattr(ha.authz, "check_acted_for", _no)
    monkeypatch.setattr(ha.member_writes, "authorize_op", _no)
    assert await ha._claims_refusal(signed, _ticket()) is None
    # A keyring this process has not loaded cannot judge the key: a wait.
    monkeypatch.setattr(ha.keyring, "loaded", lambda: False)
    with pytest.raises(ha.AuthUnavailable):
        await ha._claims_refusal(signed, _ticket())
    # Nor can a keyring this process last read too long ago.
    monkeypatch.setattr(ha.keyring, "loaded", lambda: True)
    monkeypatch.setattr(ha.keyring, "stale", lambda: True)
    with pytest.raises(ha.AuthUnavailable):
        await ha._claims_refusal(signed, _ticket())


@pytest.mark.asyncio
async def test_a_token_that_expired_since_its_write_was_held_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no(*_: Any, **__: Any) -> Any:
        return False

    monkeypatch.setattr(ha, "_check_not_revoked", lambda _token: None)
    monkeypatch.setattr(ha.revocation, "claims_revoked", _no)
    monkeypatch.setattr(ha.authz, "check_acted_for", _no)
    monkeypatch.setattr(ha.member_writes, "authorize_op", _no)
    assert await ha._claims_refusal(_auth(expires_at=2), _ticket()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("found", "revoked"),
    [
        ({}, False),
        # An outright revocation of the subject, or a cutoff after its token was issued.
        ({"sa:writer": None}, True),
        ({"sa:writer": 2}, True),
        # A cutoff at or before the issue leaves the token alone.
        ({"sa:writer": 1}, False),
        # The token itself, or the creator by a cutoff after its oldest issue.
        ({"jti-1": None}, True),
        ({"sa:creator": 2}, True),
        ({"sa:creator": 1}, False),
        # The subject that impersonated it, by a cutoff after its issue.
        ({"gw:caller": 2}, True),
        ({"gw:caller": 1}, False),
        # Its sign-in session or a parent token, outright; a parent's subject by a cutoff
        # after that parent's issue.
        ({"sess-1": None}, True),
        ({"jti-parent": None}, True),
        ({"sa:parent": 2}, True),
        ({"sa:parent": 1}, False),
    ],
)
async def test_stored_claims_are_judged_against_the_revocation_cutoffs(
    monkeypatch: pytest.MonkeyPatch, found: dict[str, int | None], revoked: bool
) -> None:
    async def _cutoffs(keys: list[str]) -> dict[str, int | None]:
        return {k: v for k, v in found.items() if k in keys}

    monkeypatch.setattr(ha.revocation, "cutoffs", _cutoffs)
    claims = _auth(
        token_id="jti-1",
        session_id="sess-1",
        parents=("jti-parent",),
        parent_subjects=("sa:parent",),
        parent_iats=(1,),
        creator="sa:creator",
        impersonated_by="gw:caller",
    )
    assert await ha.revocation.claims_revoked(claims) is revoked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roles", "removed", "revoked"),
    [
        # org.update removed the writer's, or its creator's, org admin role after the issue.
        ((Role.ORG_ADMIN,), ("o", "sa:writer", 2), True),
        ((Role.ORG_ADMIN,), ("o", "sa:creator", 2), True),
        ((Role.ORG_ADMIN,), ("o", "sa:parent", 2), True),
        # Removed before the issue, in another org, or from a token without org_admin.
        ((Role.ORG_ADMIN,), ("o", "sa:writer", 1), False),
        ((Role.ORG_ADMIN,), ("other", "sa:writer", 2), False),
        ((Role.WRITER,), ("o", "sa:writer", 2), False),
    ],
)
async def test_stored_org_admin_claims_are_judged_against_the_org_admin_removals(
    monkeypatch: pytest.MonkeyPatch,
    roles: tuple[Role, ...],
    removed: tuple[str, str, int],
    revoked: bool,
) -> None:
    org, subject, cutoff = removed
    key = ha.revocation.org_admin_key(org, subject)

    async def _cutoffs(keys: list[str]) -> dict[str, int | None]:
        return {key: cutoff} if key in keys else {}

    def _is_revoked(jti: str, *, issued_at: int | None = None) -> bool:
        return jti == key and issued_at is not None and issued_at < cutoff

    claims = _auth(
        roles=roles, creator="sa:creator", parent_subjects=("sa:parent",), parent_iats=(1,)
    )
    # Current storage, and the verifier's snapshot the admission checks first.
    monkeypatch.setattr(ha.revocation, "cutoffs", _cutoffs)
    assert await ha.revocation.claims_revoked(claims) is revoked
    _not_revoked(monkeypatch)
    monkeypatch.setattr(ha.revocation, "is_revoked", _is_revoked)
    assert (await ha._claims_refusal(claims, _ticket()) == "AUTH_REVOKED") is revoked


def _unverified() -> PermissionError:
    """A refusal by a check whose grant read failed (`fail_closed.marks_unverified`)."""
    e = PermissionError("no grant could be read")
    e.unverified = True  # type: ignore[attr-defined]
    return e


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "stored", "authorized", "expected"),
    [
        (None, False, None, None),
        (TokenError("revoked", reason="revoked"), False, None, "AUTH_REVOKED"),
        (None, True, None, "AUTH_REVOKED"),
        (None, False, PermissionError("no grant"), "AUTH_INSUFFICIENT"),
        (None, False, _unverified(), AuthUnavailable),
        (None, False, "unread", AuthUnavailable),
        # A failed read an earlier check noted is not this one's.
        (None, False, "noted before", "AUTH_INSUFFICIENT"),
    ],
)
async def test_stored_claims_are_checked_against_current_storage(
    monkeypatch: pytest.MonkeyPatch,
    fresh_grants: list[Any],
    snapshot: Exception | None,
    stored: bool,
    authorized: Exception | str | None,
    expected: str | None,
) -> None:
    asked: list[Any] = []

    def _not_revoked(token: dict[str, Any]) -> None:
        asked.append(token["sub"])
        if snapshot is not None:
            raise snapshot

    async def _revoked(_claims: Any) -> bool:
        return stored

    async def _checked(_auth: Any, op: Any, *, org: str, namespace: str, **_: Any) -> None:
        # Its grant reads see a grant another replica just wrote (`own_write_reads`).
        asked.append((op.required_role, org, namespace, sequential_reads_var.get()))
        if authorized == "unread":
            # A read noted failed before a refusal that does not carry it.
            fail_closed.note_unreadable()
            raise PermissionError("no grant")
        if authorized == "noted before":
            raise PermissionError("no grant")
        if authorized is not None:
            raise authorized

    async def _acted_for(*_: Any) -> None:
        return None

    monkeypatch.setattr(ha, "_check_not_revoked", _not_revoked)
    monkeypatch.setattr(ha.revocation, "claims_revoked", _revoked)
    monkeypatch.setattr(ha.member_writes, "authorize_op", _checked)
    monkeypatch.setattr(ha.authz, "check_acted_for", _acted_for)
    if expected is AuthUnavailable:
        # A grant the check could not read: the write waits, not refused.
        with pytest.raises(AuthUnavailable):
            await ha._claims_refusal(_auth(), _ticket())
        return
    if authorized == "noted before":
        fail_closed.note_unreadable()
    assert await ha._claims_refusal(_auth(), _ticket()) == expected
    assert asked[0] == "sa:writer"
    if expected is None:
        assert asked[1] == (Role.WRITER, "o", "n", True)
    if expected in (None, "AUTH_INSUFFICIENT"):
        # The writer's grants are read again, not served from the cache.
        assert fresh_grants == [("o", ["sa:writer"])]


@pytest.mark.asyncio
async def test_a_revocation_list_that_is_not_loaded_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _not_loaded(_token: dict[str, Any]) -> None:
        raise RevocationUnavailable("not loaded")

    monkeypatch.setattr(ha, "_check_not_revoked", _not_loaded)
    with pytest.raises(RevocationUnavailable):
        await ha._claims_refusal(_auth(), _ticket())


@pytest.mark.asyncio
async def test_a_coded_server_error_is_answered_by_its_class(store: dict[str, Any]) -> None:
    from server.core.errors import BackendUnavailableError, ValidationError

    store["write"] = ValidationError("no")
    assert await ha.admit(_ticket()) == "refused"
    store["write"] = BackendUnavailableError("down")
    assert await ha.admit(_ticket()) is None
    assert store["settled"] == [("refused", "VALIDATION_FAILED"), ("defer", "")]


_REQUEST = _ticket().request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_",
    [
        {"org": "o"},
        {**_REQUEST, "a_newer_field": True},
        {**_REQUEST, "on_expire": "a_newer_action"},
        {**_REQUEST, "citations": [{"ref": {"key": "k"}, "newer": 1}]},
    ],
)
async def test_a_request_this_build_does_not_read_waits_with_no_attempt(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, request_: dict[str, Any]
) -> None:
    """A request this build does not read back as written (a field or a value it does not
    know, at any depth) is never refused, checked or replayed without what it would drop:
    the write waits for a build that reads it."""
    _unjudged(monkeypatch)
    assert await ha.admit(_ticket(request=request_)) is None
    assert store["settled"] == [("defer", "")]


@pytest.mark.asyncio
async def test_an_update_is_run_again_as_an_update(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def _update(input: Any) -> MemoryUpdateByIdOutput:
        seen.append(input)
        return MemoryUpdateByIdOutput(updated=True)

    monkeypatch.setattr("server.memory.app.update.handle_memory_update_by_id", _update)
    request = {"org": "o", "memory_id": "m", "value": "new"}
    await ha.admit(_ticket(operation="memory.update_by_id", request=request))
    assert [(i.memory_id, i.value) for i in seen] == [("m", "new")]


@pytest.mark.asyncio
async def test_claims_no_longer_acting_for_the_org_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _acted_for(*_: Any) -> None:
        raise PermissionError("not this org")

    async def _not_revoked(_claims: Any) -> bool:
        return False

    async def _authorized(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(ha, "_check_not_revoked", lambda _token: None)
    monkeypatch.setattr(ha.revocation, "claims_revoked", _not_revoked)
    # The op's grant check admits (through an agent it owns, say): the org check alone
    # refuses.
    monkeypatch.setattr(ha.member_writes, "authorize_op", _authorized)
    monkeypatch.setattr(ha.authz, "check_acted_for", _acted_for)
    assert await ha._claims_refusal(_auth(), _ticket()) == "AUTH_INSUFFICIENT"


@pytest.mark.asyncio
async def test_the_history_policy_is_not_judged_again(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, Any]
) -> None:
    """The transports' gate judged the request; a window rule judged at admission would
    count the write's own request and the time it was held."""
    from server.identity.app import policy_gate

    async def _gate(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the history policy judged at admission")

    monkeypatch.setattr(policy_gate, "gate", _gate)
    assert await ha.admit(_ticket()) == "merged"


def test_the_ticket_is_for_the_first_commit_to_its_key_and_ends_with_the_replay() -> None:
    t = _ticket()
    with pg_held_admission.admitting(t):
        assert pg_held_admission.unrecorded_ticket() is t
        pg_held_admission.committed_verdict()
        # A later commit of the replay (a peer's conflict mark) is the write path's own.
        assert pg_held_admission.unrecorded_ticket() is None
        assert pg_held_admission.recorded()
    assert pg_held_admission.unrecorded_ticket() is None


@pytest.mark.asyncio
async def test_a_task_the_replay_started_has_no_ticket_once_the_replay_ends() -> None:
    import asyncio

    started, ended = asyncio.Event(), asyncio.Event()
    seen: list[Any] = []

    async def _later() -> None:
        started.set()
        await ended.wait()
        seen.append(pg_held_admission.unrecorded_ticket())

    with pg_held_admission.admitting(_ticket()):
        task = asyncio.create_task(_later())
        await started.wait()
    ended.set()
    await task
    assert seen == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("lands", [True, False])
async def test_the_verdict_counts_only_once_the_commit_that_recorded_it_lands(
    monkeypatch: pytest.MonkeyPatch, lands: bool
) -> None:
    from server.memory.store.pg_memory import Committed

    async def _commit(*_a: Any, **kw: Any) -> Any:
        assert kw["admitting"] is not None
        if not lands:
            raise PostgresUnavailableError("the transaction rolled back")
        return Committed(rows=[], audits=[], seqs=[], targets=[], admitted_held=True)

    monkeypatch.setattr(pg_publish, "_writer", lambda: "w")
    monkeypatch.setattr(pg_publish.pg_memory, "commit_versions", _commit)
    t = _ticket()
    with pg_held_admission.admitting(t):
        if lands:
            await pg_publish.commit([])
        else:
            with pytest.raises(PostgresUnavailableError):
                await pg_publish.commit([])
        assert pg_held_admission.recorded() is lands
        # Rolled back, the held row is still `held`: the replay's next commit judges it.
        assert pg_held_admission.unrecorded_ticket() is (None if lands else t)


@pytest.mark.asyncio
async def test_a_commit_to_other_keys_leaves_the_held_write_alone() -> None:
    class _NoStatements:
        async def fetchval(self, *_a: Any) -> Any:
            raise AssertionError("no statement for a commit to other keys")

        fetchrow = execute = fetch = fetchval

    other = {"org": "o", "namespace": "n", "agent": "b", "user_id": "-", "session_id": "-"}
    stored = [{**other, "memory_key": "k", "memory_id": "m", "version": 2}]
    with pg_held_admission.admitting(_ticket()):
        assert not await pg_held_admission.record_in_commit(_NoStatements(), _ticket(), stored, [])


@pytest.mark.asyncio
async def test_a_commit_of_two_rows_of_the_key_records_and_carries_its_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit may write an older version of the key beside its head: the verdict names
    the newest row, and the newer held writes' base moves to that row's seq."""
    recorded: list[Any] = []
    carried: list[Any] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            recorded.append(args[-1])

    async def _locked(_conn: Any, _t: Ticket) -> int:
        return 5

    async def _judgement(_conn: Any, _t: Ticket, _base: int) -> tuple[None, list[Any]]:
        return None, []

    async def _carry(_conn: Any, keys: Any, seqs: Any, versions: Any, **_kw: Any) -> None:
        carried.append((list(seqs), list(versions)))

    monkeypatch.setattr(pg_held_admission, "_locked", _locked)
    monkeypatch.setattr(pg_held_admission, "_judgement", _judgement)
    monkeypatch.setattr(pg_held_admission, "carry_base", _carry)
    row = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
    stored = [
        {**row, "memory_key": "k", "memory_id": "old", "version": 2},
        {**row, "memory_key": "k", "memory_id": "new", "version": 3},
    ]
    seqs = [("o", "n", 7), ("o", "n", 8)]
    assert await pg_held_admission.record_in_commit(_Conn(), _ticket(), stored, seqs)
    assert recorded == [{"memory_id": "new", "version": 3}]
    assert carried == [([8], [3])]


@pytest.mark.asyncio
async def test_a_held_write_is_labelled_high_as_its_row_would_be_and_audited_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held write is high when its request is labelled high or its text reads high, and
    the export's audit names each high one by its key and held id (that the export audits
    them is the integration export test's)."""
    from server.erasure.app import handlers

    rows: list[dict[str, object]] = [
        {"namespace": "n", "memory_key": "k1", "held_id": "h1", "request": {"value": "a dog"}},
        {
            "namespace": "n",
            "memory_key": "k2",
            "held_id": "h2",
            "request": {"value": "a dog", "sensitivity": "high"},
        },
    ]
    monkeypatch.setattr(handlers, "reads_high", lambda text: "secret" in text)
    rows.append(
        {"namespace": "m", "memory_key": "k3", "held_id": "h3", "request": {"value": "secret"}}
    )
    handlers._label_held_high(rows)
    assert [r["sensitivity"] for r in rows] == ["", "high", "high"]

    emitted: list[tuple[str, Any]] = []

    async def _emit_many(_event: str, *, namespace: str, subjects: Any, **_: Any) -> None:
        emitted.append((namespace, subjects))

    monkeypatch.setattr(handlers.audit, "emit_many", _emit_many)
    await handlers._audit_high_rows("o", rows, handlers._HELD_SUBJECT)
    assert emitted == [
        ("n", [{"memory_key": "k2", "held_id": "h2"}]),
        ("m", [{"memory_key": "k3", "held_id": "h3"}]),
    ]


def test_holding_waits_for_the_migration_its_file_names() -> None:
    """The fleet gate's number is the admission's ClickHouse migration, which has no
    statement: it marks the builds that admit held writes, and whose clears, pins, tags and
    locks supersede or carry them."""
    from pathlib import Path

    from server.core.schema.migrate import split_statements
    from server.memory.app import held_writes

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    files = sorted(p.name for p in migrations.glob(f"{held_writes.ADMISSION_MIGRATION:03d}_*.sql"))
    assert files == [f"{held_writes.ADMISSION_MIGRATION:03d}_memory_held_admission.sql"]
    assert split_statements((migrations / files[0]).read_text()) == []


@pytest.mark.asyncio
async def test_a_clear_or_an_export_of_a_scope_postgres_cannot_store_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No row can hold a NUL: the clear supersedes nothing and the export lists nothing,
    without a statement Postgres would refuse."""
    from server.core import pg
    from server.erasure.store import exports
    from server.memory.store import pg_held

    def _no_statement(*_: Any, **__: Any) -> Any:
        raise AssertionError("no statement runs")

    monkeypatch.setattr(pg, "transaction", _no_statement)
    monkeypatch.setattr(pg, "fetch", _no_statement)
    assert await pg_held.clear("o", "n\x00", None, None) == 0
    assert await pg_held.clear("o", "n", "u\x00", None) == 0
    assert await exports.export_held_writes("o", "namespace", "n\x00", limit=10) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authority", "enabled", "loaded"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_the_workers_child_loads_the_token_state_the_claims_check_reads(
    monkeypatch: pytest.MonkeyPatch, authority: bool, enabled: bool, loaded: bool
) -> None:
    """The admission runs in the workers' child by default: it loads the revocation list
    and the keyring there, as a process serving requests does, while the admission runs
    (the Postgres authority, the worker on)."""
    from server import boot, worker_main

    state = object()

    async def _token_state() -> list[Any]:
        return [state]

    monkeypatch.setattr(boot, "start_token_state", _token_state)
    monkeypatch.setattr(worker_main.pg, "enabled", lambda: authority)
    monkeypatch.setattr(settings, "pg_held_admission_enabled", enabled)
    assert await worker_main._start_token_state() == ([state] if loaded else [])


@pytest.mark.asyncio
async def test_an_admission_past_its_time_waits_with_no_attempt(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow admission is cancelled at the batch's budget and records nothing: it keeps
    its lease and counts no attempt, whatever was slow, so an acknowledged write is never
    refused for it. Its model calls are for the write's org, namespace, writer and user."""
    from server.llm import customer

    seen: list[Any] = []

    async def _slow(_input: Any) -> None:
        seen.append(customer.attribution())
        await asyncio.sleep(10)

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        return [_ticket()]

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _slow)
    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    # Each admission gets the batch's budget, not the lease.
    assert await ha.admit_batch(10, 60, 0.05) == {"waiting": 1}
    assert store["settled"] == []
    t = _ticket()
    assert seen == [customer.Attribution(t.key[0], t.key[1], t.principal["subject"], t.key[3])]


@pytest.mark.asyncio
async def test_the_writes_a_pass_did_not_start_are_released(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the batch's budget no write starts; those left are released for the next pass
    and counted as waiting."""
    tickets = [_ticket(held_id=f"00000000-0000-0000-0000-00000000000{n}") for n in (1, 2, 3)]

    async def _slow(_input: Any) -> None:
        await asyncio.sleep(10)

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        return tickets

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _slow)
    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    assert await ha.admit_batch(10, 60, 0.05) == {"waiting": 3}
    assert store["released"] == [[tickets[1].held_id, tickets[2].held_id]]


@pytest.mark.asyncio
async def test_a_store_failure_leaves_the_batchs_writes_held(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _store_down(_t: Ticket) -> Any:
        raise PostgresUnavailableError("down")

    monkeypatch.setattr(pg_held_admission, "prejudge", _store_down)

    async def _lease(_limit: int, _lease_s: float, *, refused: list[str]) -> list[Ticket]:
        return [_ticket(), _ticket(held_id="00000000-0000-0000-0000-000000000002")]

    monkeypatch.setattr(pg_held_admission, "lease_batch", _lease)
    assert await ha.admit_batch(10, 60, 30) == {"waiting": 2}
    # Left as leased: no deferral and no attempt recorded.
    assert store["settled"] == []


@pytest.mark.parametrize(
    ("error", "waits"),
    [
        (RevocationUnavailable("not loaded"), True),
        (PostgresUnavailableError("down"), True),
        (TimeoutError(), True),
        (ConnectionResetError("reset"), True),
        (HTTPException(503, {"code": "BACKEND_UNAVAILABLE"}), False),
        (RuntimeError("bug"), False),
    ],
)
@pytest.mark.asyncio
async def test_a_claims_check_that_cannot_be_read_is_an_outage(
    error: Exception, waits: bool
) -> None:
    assert await ha._outage(error) is waits


@pytest.mark.asyncio
async def test_a_retryable_server_error_is_an_outage_and_a_refusal_is_not() -> None:
    from server.core.errors import BackendUnavailableError, ValidationError

    assert await ha._outage(BackendUnavailableError("down")) is True
    assert await ha._outage(ValidationError("bad")) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "settled"), [(False, ("defer", "")), (True, ("defer", "ADMISSION_FAILED"))]
)
async def test_a_failed_connection_waits_only_while_clickhouse_answers_no_probe(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, answers: bool, settled: Any
) -> None:
    """A connection that failed while ClickHouse answers a probe is the request's own: it
    counts an attempt, so the cap ends a write that keeps failing that way."""
    from server.core import ch_errors

    async def _answers() -> bool:
        return answers

    monkeypatch.setattr(ch_errors, "clickhouse_answers", _answers)
    store["write"] = OperationalError("HTTP 502 from the proxy")
    assert await ha.admit(_ticket()) is None
    assert store["settled"] == [settled]


@pytest.mark.asyncio
async def test_the_replay_reads_as_the_request_did(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token reading its own user, unpinned, reads as the user its request named, as the
    transports bind it; with no user named the write fails as the request would have."""
    from server.identity.app.request_scope import request_scope

    seen: list[Any] = []

    async def _write(_input: Any) -> MemorySetOutput:
        seen.append(request_scope())
        return MemorySetOutput(version=1, memory_id="m")

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _write)
    own_user = _principal(_auth(read_scope="own_user"))
    request = {**_ticket().request, "user_id": "u1"}
    assert await ha.admit(_ticket(principal=own_user, request=request)) == "merged"
    assert (seen[0].scope, seen[0].user_id) == ("own_user", "u1")
    await ha.admit(_ticket(principal=own_user))
    assert len(seen) == 1
    assert store["settled"][-1] == ("refused", "IDENTITY_INCOMPLETE")


@pytest.mark.asyncio
async def test_the_sweep_reads_on_from_where_its_last_pass_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.workers import held_erasure_sweep

    asked: list[str] = []
    left: list[str] = []

    async def _sweep(_limit: int, after: str) -> tuple[int, str]:
        asked.append(after)
        return 0, "2030-01-01T00:00:00+00:00|h|e"

    async def _verdicts(hours: float, _limit: int) -> int:
        asked.append(f"{hours} h")
        return 0

    monkeypatch.setattr(pg_held_admission, "sweep_erased", _sweep)
    monkeypatch.setattr(pg_held_admission, "sweep_verdicts", _verdicts)
    monkeypatch.setattr(held_erasure_sweep.pass_context, "resume_cursor", lambda: "c1")
    monkeypatch.setattr(held_erasure_sweep.pass_context, "set_cursor", left.append)
    monkeypatch.setattr(settings, "pg_held_verdict_retention_hours", 3.0)
    await held_erasure_sweep.run_pass()
    assert asked == ["c1", "3.0 h"]
    assert left == ["2030-01-01T00:00:00+00:00|h|e"]


@pytest.mark.asyncio
async def test_the_grants_of_every_holder_of_the_token_are_read_again(
    monkeypatch: pytest.MonkeyPatch, fresh_grants: list[Any]
) -> None:
    """A derived token's write is capped by its creator's and parents' grants too, so the
    claims check drops their cached grants with the writer's."""
    _not_revoked(monkeypatch)
    derived = _auth(creator="sa:creator", parent_subjects=("sa:parent",), parent_iats=(1,))
    assert await ha._claims_refusal(derived, _ticket()) is None
    assert fresh_grants[0] == ("o", ["sa:writer", "sa:creator", "sa:parent"])


@pytest.mark.asyncio
async def test_a_grant_removed_since_the_cache_read_it_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer's grants this process cached before a removal elsewhere are read again,
    so the removal refuses the write."""
    from server.core import grant_cache

    granted = {"sa:writer": True}

    async def _read(_org: str, subject: str) -> Any:
        return SimpleNamespace(spellings=frozenset({subject}), writes=granted[subject])

    async def _authorize(auth: AuthInfo, _op: Any, *, org: str, **_: Any) -> None:
        if not (await grant_cache.grant_map(org, auth.subject)).writes:
            raise PermissionError("no grant")

    _not_revoked(monkeypatch)
    monkeypatch.setattr(grant_cache, "_read", _read)
    monkeypatch.setattr(grant_cache, "_writes", lambda _org, _kind: 0)
    monkeypatch.setattr(grant_cache, "_unread", lambda _writes: False)
    monkeypatch.setattr(ha.member_writes, "authorize_op", _authorize)
    grant_cache.clear()
    try:
        assert (await grant_cache.grant_map("o", "sa:writer")).writes  # cached
        granted["sa:writer"] = False  # removed by another process
        assert await ha._claims_refusal(_auth(), _ticket()) == "AUTH_INSUFFICIENT"
    finally:
        grant_cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(("lease_s", "budget_s"), [(30.0, 10.0), (60.0, 20.0), (600.0, None)])
async def test_each_admission_gets_a_third_of_the_lease_or_the_deadline_floor(
    monkeypatch: pytest.MonkeyPatch, lease_s: float, budget_s: float | None
) -> None:
    from server.memory.workers import held_admission as worker
    from server.workers.registry import DEADLINE_FLOOR_SECONDS

    given: list[tuple[int, float, float]] = []

    async def _batch(limit: int, lease: float, budget: float) -> dict[str, int]:
        given.append((limit, lease, budget))
        return {}

    async def _backlog(_refused: Any) -> tuple[int, int, int]:
        return 0, 0, 0

    monkeypatch.setattr(ha, "admit_batch", _batch)
    monkeypatch.setattr(pg_held_admission, "backlog", _backlog)
    monkeypatch.setattr(settings, "pg_held_admission_lease_seconds", lease_s)
    monkeypatch.setattr(settings, "pg_held_admission_batch_rows", 7)
    await worker.run_pass()
    assert given == [(7, lease_s, budget_s or DEADLINE_FLOOR_SECONDS / 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("counts", "idle"), [({}, True), ({"waiting": 1}, False)])
async def test_the_admission_idles_only_after_a_pass_that_leased_nothing(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], idle: bool
) -> None:
    from server.memory.workers import held_admission as worker

    idled: list[bool] = []

    async def _batch(*_: Any) -> dict[str, int]:
        return dict(counts)

    async def _backlog(_refused: Any) -> tuple[int, int, int]:
        return 1, 5, 0

    monkeypatch.setattr(ha, "admit_batch", _batch)
    monkeypatch.setattr(pg_held_admission, "backlog", _backlog)
    monkeypatch.setattr(worker.pass_context, "mark_idle", lambda: idled.append(True))
    await worker.run_pass()
    assert idled == ([True] if idle else [])


@pytest.mark.parametrize(
    ("org", "role", "carries"),
    [
        ("o", Role.ORG_ADMIN, True),
        ("*", Role.ORG_ADMIN, False),
        ("", Role.ORG_ADMIN, False),
        ("o", Role.WRITER, False),
    ],
)
def test_only_an_org_admin_role_on_one_org_is_carried(org: str, role: Role, carries: bool) -> None:
    """A wildcard or empty org names no one org whose admin role could be removed."""
    assert ha.revocation.carries_org_admin(_auth(org=org, roles=(role,))) is carries


@pytest.mark.asyncio
async def test_bounds_at_0_stop_new_holds_but_not_the_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback drains the table with both bounds at 0: nothing new is held, and the
    writes already held are still admitted."""
    from server.core import pg
    from server.memory.app import held_writes
    from server.memory.workers import held_admission as worker

    passes: list[float] = []

    async def _batch(_limit: int, lease: float, _budget: float) -> dict[str, int]:
        passes.append(lease)
        return {"committed": 1}

    read: list[Any] = []

    async def _backlog(refused: Any) -> tuple[int, int, int]:
        read.append(refused)
        return 2, 40, 1

    async def _refused() -> list[str]:
        return ["suspended"]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    monkeypatch.setattr(ha, "admit_batch", _batch)
    monkeypatch.setattr(pg_held_admission, "backlog", _backlog)
    monkeypatch.setattr(worker.org_registry, "work_refused", _refused)
    assert held_writes.holding()
    for bound in ("pg_held_writes_per_namespace", "pg_held_writes_per_org"):
        with monkeypatch.context() as each:
            each.setattr(settings, bound, 0)
            assert not held_writes.holding()
        assert held_writes.holding()
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 0)
    # The outcome names what a rollback's drain waits on: the writes a pass may take apart
    # from those of the orgs that are not active.
    assert await worker.run_pass() == {
        "committed": 1,
        "held": 2,
        "oldest_held_s": 40,
        "held_inactive_orgs": 1,
    }
    assert len(passes) == 1 and read == [["suspended"]]
