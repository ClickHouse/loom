"""`grants.resolve` answers, for each spelling a namespace admin sends, the person's live
grant on the namespace it folds onto, as the gate reads it, or none.

A spelling folds as a grant row's subject does in the `grants.list` fold, by the one map
every grant fold reads: onto the person whose login handle or verified email it is, or who
holds it as a verified alias that ties them (`aliases.alias_holders`), the person
`grants.create` writes a grant to it for, else onto itself in any case. Only the rows the
gate's grant map reads answer for the person: it holds a person's verified aliases, but none
at an address beyond ASCII, so a row stored under such an address that only a verified alias
ties admits nobody. The statements run on clickhouse-local
against the production table definitions (those tests skip without the binary); the
answer's order, the statements sent, the bounds, the gate, the refusal of a failed read and
the audit row an answer writes, of a count and keyed hashes and nothing of the answer, are
checked without it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.auth import aliases, bot_flags
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.code.app import member_writes
from server.core import ch_params, grant_cache, mode_steps, pg
from server.core.ch import sequential_reads_active
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
)
from server.identity.api.models_grants import (
    RESOLVE_MAX_SUBJECTS,
    GrantsListInput,
    GrantsResolveInput,
)
from server.identity.app import namespace_inventory
from server.identity.app.grants import (
    RESOLVE_AUDIT_LABEL,
    handle_grants_list,
    handle_grants_resolve,
    resolve_audit_subject,
)
from server.identity.domain.grants import GrantCover
from server.identity.store import grants as grants_repo
from server.observability import audit
from server.operations.base import Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import post_rows
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import principal

_needs_ch = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"
_T0 = datetime(2026, 1, 1)
# The head of the read, apart from the statement it folds, of the person each granted or
# asked spelling folds onto.
_FOLD = "SELECT spelling, person, stranded, shared"
RESOLVE = OPERATIONS_BY_NAME["grants.resolve"]


def _resolve(*subjects: str) -> GrantsResolveInput:
    return GrantsResolveInput(org=ORG, namespace=NS, subjects=list(subjects))


def _answer(subject: str, role: str, status: str = "active", seconds: int = 0) -> dict[str, Any]:
    return {
        "subject": subject,
        "role": role,
        "status": status,
        "granted_at": _T0 + timedelta(seconds=seconds),
        "granted_by": "admin",
    }


# --------------------------------------------------------------------------- no binary


def test_the_op_is_a_namespace_admins_audited_read_that_keeps_no_answer() -> None:
    assert RESOLVE.required_role is Role.ADMIN
    assert RESOLVE.required_role is OPERATIONS_BY_NAME["grants.create"].required_role
    assert RESOLVE.idempotent and RESOLVE.audit and not RESOLVE.read_only
    assert not RESOLVE.replays
    assert not RESOLVE.skip_namespace_authz and not RESOLVE.row_scoped
    assert not RESOLVE.deployment_scoped


async def test_every_spelling_is_answered_in_order_from_three_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    covered = {**_answer("bob@example.com", "writer"), "asks": ["Bob", "bob"]}
    sequential: list[bool] = []

    def recorded(rows: list[dict[str, Any]]) -> Any:
        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sequential.append(sequential_reads_active())
            return rows

        return answer

    ch = (
        RecordingCH()
        .on("FROM loom.person_aliases FINAL", recorded([]))
        .on(_FOLD, recorded([]))
        .on("FROM loom.namespace_grants FINAL", recorded([covered]))
        .install(monkeypatch)
    )

    out = await handle_grants_resolve(_resolve("Bob", "nobody@example.com", "bob", "Bob"))

    assert [(r.asked, r.subject, r.role, r.status) for r in out.rows] == [
        ("Bob", "bob@example.com", "writer", "active"),
        ("nobody@example.com", None, None, None),
        ("bob", "bob@example.com", "writer", "active"),
        ("Bob", "bob@example.com", "writer", "active"),
    ]
    assert out.rows[1].model_dump() == {
        "asked": "nobody@example.com",
        "subject": None,
        "role": None,
        "status": None,
        "granted_at": None,
        "granted_by": None,
    }
    # The aliases at the emails sent and at the addresses granted on the namespace, which
    # the statement reads itself (no account is asked for), then the person each spelling
    # folds onto, read apart, and the grants once for every spelling; no alias found, so no
    # admission read between them.
    directory, fold, statement = ch.statements()
    assert "SELECT DISTINCT tie_key" not in directory.sql
    assert "position(subject, '@')" in directory.sql
    assert (directory.params["org"], directory.params["granted_on"]) == (ORG, [NS])
    assert ["nobody@example.com"] in directory.params.values()
    # Each spelling is read once, however often it is sent.
    for read in (fold, statement):
        assert read.params["asked0"] == [("Bob",), ("nobody@example.com",), ("bob",)]
        assert (read.params["org"], read.params["ns"]) == (ORG, NS)
    assert statement.params["folds0"] == []
    # Read past a grant or an alias another replica just wrote: the caller's next write
    # follows the answer.
    assert sequential == [True, True, True]


@pytest.mark.parametrize(
    "failing",
    [
        "FROM loom.person_aliases FINAL",
        _FOLD,
        "FROM loom.namespace_grants FINAL",
    ],
)
async def test_a_failed_read_refuses_the_call_and_answers_no_one_as_ungranted(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A server error the client passes through as it is (a table a replica lacks) is
    answered with the op's own 503, never as no grant."""

    def fails(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Unknown table expression identifier 'loom.x'", 60)

    ch = (
        RecordingCH()
        .on(failing, fails)
        .on("FROM loom.person_aliases FINAL", [])
        .on(_FOLD, [])
        .install(monkeypatch)
    )

    with pytest.raises(BackendUnavailableError) as refused:
        await handle_grants_resolve(_resolve("alice@example.com"))

    assert refused.value.status_code == 503
    detail = refused.value.to_detail()
    assert (detail["code"], detail["reason"], detail["retryable"]) == (
        "BACKEND_UNAVAILABLE",
        "grant_directory_unread",
        True,
    )
    assert ch.statements()[-1].sql.count(failing)


@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        (BackendTimeoutError("the read ran past its deadline"), 504),
        (OverloadedError("ClickHouse is short of memory; retry shortly", retry_after_s=5), 503),
    ],
)
async def test_a_store_refusal_of_its_own_is_answered_as_raised(
    monkeypatch: pytest.MonkeyPatch, refusal: LoomServerError, status: int
) -> None:
    async def refuses(*_: Any, **__: Any) -> dict[str, Any]:
        raise refusal

    RecordingCH().on("FROM loom.person_aliases FINAL", []).install(monkeypatch)
    monkeypatch.setattr(grants_repo, "covering", refuses)
    with pytest.raises(type(refusal)) as raised:
        await handle_grants_resolve(_resolve("alice@example.com"))
    assert raised.value is refusal and refusal.status_code == status


async def test_a_spelling_postgres_cannot_store_leaves_the_others_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a statement whose arguments hold such text is not sent
    and answers no rows, which would answer everyone as ungranted: the spelling is left
    out of every statement instead, and names no row."""
    sent: list[tuple[Any, ...]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(args)
        if pg.unstorable(args):
            return []
        if "loom.person_aliases" in sql:  # the aliases at the emails sent and granted
            return []
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": "alice"}]
        if "FROM loom.namespaces" in sql:
            return [{"owner_email": "alice", "contact_email": "alice@example.com"}]
        return [{**_answer("alice", "admin"), "person": "alice", "gate_reads": True}]

    async def ready(step: str) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "ready", ready)

    out = await handle_grants_resolve(
        _resolve("bad\x00name", "bad\x00@example.com", "alice@example.com")
    )

    assert [(r.asked, r.subject, r.role) for r in out.rows] == [
        ("bad\x00name", None, None),
        ("bad\x00@example.com", None, None),
        ("alice@example.com", "alice", "admin"),
    ]
    assert not any(pg.unstorable(args) for args in sent)
    # The aliases at the storable email sent and at the addresses granted on the namespace.
    assert sent[0] == (ORG, ["alice@example.com"], [NS])
    # The fold is asked for the one person the spellings name, each subject with its person
    # and whether only an alias ties it.
    assert sent[-1][2:] == (["alice"], ["alice"], [False], ["alice"])


async def test_the_postgres_fold_reads_the_gates_rows_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_pg_covering` marks each granted subject only a verified alias ties at an address
    beyond ASCII, which the gate's grant map does not hold, asks for no person by a spelling
    two accounts hold, and answers only a person whose row the gate reads (`gate_reads`)."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    subjects = ["kïm@old.example.com", "pia", "pia@old.example.com", "desk@example.com"]
    accounts = [
        {"owner_email": "kim", "contact_email": "kim@example.com"},
        {"owner_email": "pia", "contact_email": "pia@example.com"},
        {"owner_email": "sam", "contact_email": "desk@example.com"},
        {"owner_email": "sue", "contact_email": "desk@example.com"},
    ]

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": s} for s in subjects]
        if "FROM loom.namespaces" in sql:
            return accounts
        return [{**_answer("pia", "viewer"), "person": "pia", "gate_reads": True}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    held = {"kïm@old.example.com": "kim", "pia@old.example.com": "pia"}

    covers = await grants_repo.covering(
        ORG, NS, ["kim", "pia@old.example.com", "desk@example.com"], held=held
    )

    assert {s: (c.subject, c.role) for s, c in covers.items()} == {
        "pia@old.example.com": ("pia", "viewer")
    }
    sql, args = sent[-1]
    assert "WHERE gate_reads AND person = ANY($6::text[])" in sql
    assert args[2:] == (
        subjects,
        ["kim", "pia", "pia", "sam"],
        [True, False, False, False],
        ["kim", "pia"],
    )


async def test_thousands_of_alias_addresses_on_a_namespace_bind_a_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read binds a namespace's alias addresses, or their persons, whole in one
    parameter: ClickHouse refuses a form field past its limit, which would fail every
    listing and answer every resolve 503."""
    n = 3000
    addresses = [f"person-{i:05d}@old-mail.example.com" for i in range(n)]
    found = [
        {"tie_key": a, "owner_email": f"person-{i:05d}", "contact_email": a, "alias": 1}
        for i, a in enumerate(addresses)
    ]
    accounts = [
        {
            "owner_email": f"person-{i:05d}",
            "contact_email": f"person-{i:05d}@example.com",
            "active": True,
            "verified": True,
        }
        for i in range(n)
    ]
    ch = (
        RecordingCH()
        .on("FROM loom.person_aliases FINAL", found)
        .on("SELECT DISTINCT owner_email, contact_email", accounts)
        .on("loom.namespace_grants", [])
        .install(monkeypatch)
    )

    await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))
    await namespace_inventory._member_count(ORG, [NS])
    await handle_grants_resolve(_resolve(addresses[0], "nobody@example.com"))

    assert not ch_params.fits(addresses)
    for statement in ch.statements():
        for value in statement.params.values():
            if isinstance(value, list):
                assert ch_params.fits(value), statement.sql[:80]
    admissions = ch.statements("SELECT DISTINCT owner_email, contact_email")
    assert len(admissions) == 3
    for admission in admissions:
        bound = [v for k, v in admission.params.items() if k.startswith("addresses")]
        assert len(bound) > 1 and sorted(a for part in bound for a in part) == addresses
    # Every alias admitted reaches each fold, bound a field at a time too.
    folds = ch.statements(_FOLD)
    assert len(folds) == 3
    for fold in folds:
        held = [r for k, v in fold.params.items() if k.startswith("held") for r in v]
        assert sorted(a for a, _ in held) == addresses


async def test_a_list_and_its_count_read_without_waiting_for_other_replicas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only grants.resolve, whose answer the caller's next grant write follows, reads past
    another replica's write; grants.list and the member count do not wait for one."""
    sequential: list[bool] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        return []

    RecordingCH().on("FROM loom.person_aliases FINAL", answer).on(
        "loom.namespace_grants", answer
    ).install(monkeypatch)

    await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))
    await namespace_inventory._member_count(ORG, [NS])

    # Each the aliases, the fold and the grants.
    assert sequential == [False] * 6


class _AuditStore:
    """The audit store: keeps each insert's table and rows."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


async def _audited(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], covered: dict[str, GrantCover]
) -> tuple[Any, list[tuple[str, list[dict[str, Any]]]]]:
    """A grants.resolve call of `asked` whose grants cover the spellings of `covered`, run
    through the handler and the rows the transport writes after it: its answer and the
    inserts the audit store took."""

    async def holders(org: str, addresses: Any, **_: Any) -> dict[str, str]:
        return {}

    async def covering(org: str, namespace: str, spellings: Any, **_: Any) -> dict[str, Any]:
        return covered

    monkeypatch.setattr(aliases, "alias_holders", holders)
    monkeypatch.setattr(grants_repo, "covering", covering)
    store = _AuditStore()
    monkeypatch.setattr(audit, "get_client", lambda: store)
    sent = _resolve(*asked)
    out = await handle_grants_resolve(sent)
    await post_rows.post_handler_rows(
        RESOLVE,
        transport="http",
        request_id="req-1",
        org=ORG,
        namespace=NS,
        agent="-",
        actor="ops",
        input_obj=sent,
        elapsed_ms=3,
        response_body=out.model_dump(mode="json"),
        idem=(None, None),
        replay_headers={},
    )
    await audit.drain(timeout_s=5)
    return out, store.inserts


_COVER = GrantCover("bob", "writer", "active", _T0, "admin")


def _keyed(*spellings: str) -> list[str]:
    """The row's `spelling_hmac` for `spellings`, already lower-cased and distinct, on
    `ORG`/`NS`: the keyed hash of the compact JSON the audit page describes."""
    return sorted(audit.keyed(RESOLVE_AUDIT_LABEL, f'["{ORG}","{NS}","{s}"]') for s in spellings)


def _row_hashes(org: str, namespace: str, *asked: str) -> list[str]:
    subject = resolve_audit_subject(
        GrantsResolveInput(org=org, namespace=namespace, subjects=list(asked)), None
    )
    return list(subject["spelling_hmac"])


def test_a_spelling_hashes_apart_on_another_namespace_and_in_another_org() -> None:
    """Fails when the hash is not bound to the row's scope: an admin of one namespace, who
    reads another's rows as a viewer, could call grants.resolve on their own with a guessed
    address and match the value. The spelling's case, the org's and namespace's case and
    text beyond ASCII, and a quote in a spelling are hashed as the audit page says."""
    here = _row_hashes(ORG, NS, "Bob@Example.com")
    beside = _row_hashes(ORG, "other", "bob@example.com")
    elsewhere = _row_hashes("o2", NS, "bob@example.com")

    assert here == _keyed("bob@example.com")
    assert len({*here, *beside, *elsewhere}) == 3
    assert _row_hashes("ö", "nä", "Ünï@example.com") == [
        audit.keyed(RESOLVE_AUDIT_LABEL, '["ö","nä","ünï@example.com"]')
    ]
    assert _row_hashes("Acme", "Team-A", 'B"ob@Example.com') == [
        audit.keyed(RESOLVE_AUDIT_LABEL, '["Acme","Team-A","b\\"ob@example.com"]')
    ]


async def test_an_answer_writes_one_audit_row_of_a_count_and_keyed_hashes_naming_no_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an answer leaves no audit row, or a row that names a spelling sent, holds a
    hash of one that a guess without the root secret can confirm, or holds anything of the
    answer: the call tells an admin which member holds each address, any viewer of the
    namespace reads the row, and `loom.audit_log` outlives an erasure."""
    asked = ["Bob@Example.com", "nobody@example.com", "bob@example.com", "Bob@Example.com"]
    covered = {"Bob@Example.com": _COVER, "bob@example.com": _COVER}

    _, inserts = await _audited(monkeypatch, asked, covered)

    ((table, (row,)),) = inserts
    assert table == "loom.audit_log"
    assert (row["event_type"], row["org"], row["namespace"], row["actor"]) == (
        "grants.resolve",
        ORG,
        NS,
        "ops",
    )
    assert json.loads(row["subject"]) == {
        "org": ORG,
        "namespace": NS,
        "asked": 4,
        "spelling_hmac": _keyed("bob@example.com", "nobody@example.com"),
    }
    written = json.dumps(row, default=str).lower()
    assert not [a for a in asked if a.lower() in written]
    # What a reader without the secret can compute of a guess is in no row.
    for guess in ("bob@example.com", "nobody@example.com"):
        unkeyed = (audit.digest(guess)["sha256"], hashlib.sha256(guess.encode()).hexdigest())
        assert not [h for h in unkeyed if h in written]


async def test_another_root_secret_keys_every_spelling_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hashes are keyed by the root secret: after a rotation the same spelling hashes to
    another value, so rows written before and after it no longer match."""
    _, before = await _audited(monkeypatch, ["bob@example.com"], {})
    monkeypatch.setattr(settings, "jwt_secret", settings.jwt_secret + "-rotated")
    _, after = await _audited(monkeypatch, ["bob@example.com"], {})

    ((_, (old,)),), ((_, (new,)),) = before, after
    assert (
        json.loads(old["subject"])["spelling_hmac"] != json.loads(new["subject"])["spelling_hmac"]
    )


async def test_a_one_spelling_calls_row_is_the_same_whether_a_grant_covers_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of a call that sends one address says whether a member holds it:
    any viewer of the namespace reads the row (`audit.list`). The answers differ; the rows
    do not."""
    member, member_rows = await _audited(
        monkeypatch, ["bob@example.com"], {"bob@example.com": _COVER}
    )
    stranger, stranger_rows = await _audited(monkeypatch, ["bob@example.com"], {})

    assert (member.rows[0].subject, stranger.rows[0].subject) == ("bob", None)
    ((_, (member_row,)),), ((_, (stranger_row,)),) = member_rows, stranger_rows
    assert member_row["subject"] == stranger_row["subject"]
    assert json.loads(member_row["subject"]) == {
        "org": ORG,
        "namespace": NS,
        "asked": 1,
        "spelling_hmac": _keyed("bob@example.com"),
    }


def test_one_to_five_hundred_spellings_of_at_most_320_characters() -> None:
    assert (
        len(_resolve(*(f"p{i}@example.com" for i in range(RESOLVE_MAX_SUBJECTS))).subjects) == 500
    )
    for bad in ([], [f"p{i}@example.com" for i in range(501)], [""], ["x" * 321]):
        with pytest.raises(ValidationError):
            GrantsResolveInput(org=ORG, namespace=NS, subjects=bad)


def test_a_refused_body_repeats_no_address() -> None:
    with pytest.raises(ValidationError) as refused:
        GrantsResolveInput(org=ORG, namespace=NS, subjects=["alice@example.com", "x" * 321])
    assert "alice@example.com" not in str(refused.value)
    assert "xxxx" not in str(refused.value)


def test_a_spelling_with_a_lone_surrogate_is_refused_before_either_store_reads_it() -> None:
    """Fails when such a spelling reaches a handler: ClickHouse's client refuses the call
    (422) while Postgres leaves it out and answers it null."""
    with pytest.raises(ValidationError) as refused:
        GrantsResolveInput(org=ORG, namespace=NS, subjects=["alice@example.com", "bad\ud800@x.io"])
    assert [e["loc"] for e in refused.value.errors()] == [("subjects", 1)]
    assert "bad" not in str(refused.value)


class _Posted:
    """A transport answering grants.resolve, recording each body."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        return {"rows": [{"asked": s, "subject": None} for s in body["subjects"]]}


async def test_the_sdk_sends_each_spelling_and_refuses_one_string() -> None:
    from loom.grants import GrantsClient

    transport = _Posted()
    client = GrantsClient(SimpleNamespace(org=ORG, namespace=NS, transport=transport))

    rows = await client.resolve(("alice@example.com", "bob"))
    with pytest.raises(TypeError):
        await client.resolve("alice@example.com")

    assert [r["asked"] for r in rows] == ["alice@example.com", "bob"]
    assert transport.bodies == [
        {"org": ORG, "namespace": NS, "subjects": ["alice@example.com", "bob"]}
    ]


@pytest.fixture
def no_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    """No caller holds a grant row: each is gated on its token's own roles."""

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)


async def _refusal(role: Role, op: str) -> str | None:
    """The gate's refusal of a caller holding `role` on the namespace, None when admitted."""
    auth = principal(role, org=ORG, namespaces=(NS,), subject=f"{role.name.lower()}-person")
    try:
        await member_writes.authorize_op(auth, OPERATIONS_BY_NAME[op], org=ORG, namespace=NS)
    except PermissionError as e:
        return f"{type(e).__name__}: {e}"
    return None


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER])
async def test_a_caller_below_admin_is_refused_as_the_other_grant_writes_refuse_it(
    no_grants: None, role: Role
) -> None:
    refusal = await _refusal(role, "grants.resolve")
    assert refusal is not None
    assert refusal == await _refusal(role, "grants.create") == await _refusal(role, "grants.revoke")


async def test_an_admin_of_the_namespace_is_admitted(no_grants: None) -> None:
    assert await _refusal(Role.ADMIN, "grants.resolve") is None


async def test_an_admin_of_another_namespace_is_refused_as_for_grants_create(
    no_grants: None,
) -> None:
    auth = principal(Role.ADMIN, org=ORG, namespaces=("elsewhere",), subject="admin-elsewhere")
    refusals = []
    for op in ("grants.resolve", "grants.create"):
        with pytest.raises(PermissionError) as refused:
            await member_writes.authorize_op(auth, OPERATIONS_BY_NAME[op], org=ORG, namespace=NS)
        refusals.append(str(refused.value))
    assert refusals[0] == refusals[1]


async def test_a_grants_only_service_account_holding_admin_is_admitted(no_grants: None) -> None:
    """Fails when a bot registered grants-only, holding admin on the namespace and nothing
    else, is refused the op: a reconciler's token reads who is covered before it grants."""
    auth = AuthInfo(
        subject="sa:grants-bot",
        org=ORG,
        namespaces=(NS,),
        roles=(),
        ns_roles=((NS, "admin"),),
        is_service_account=True,
        bot_flags=BotFlags(grants_only=True),
    )
    op = OPERATIONS_BY_NAME["grants.resolve"]
    assert bot_flags.refusal(auth, op, ORG, NS) is None
    await member_writes.authorize_op(auth, op, org=ORG, namespace=NS)


# --------------------------------------------------------------------- clickhouse-local


@dataclass
class _Grant:
    subject: str
    role: str
    seconds: int
    status: str = "active"
    revoked: bool = False
    namespace: str = NS
    granted_by: str = "admin"


@dataclass
class _Account:
    handle: str
    email: str
    # A password account's email is verified only when linked; an SSO account's always is.
    password: bool = False
    linked: bool = False
    active: bool = True


@dataclass
class _Alias:
    person: str
    address: str
    state: str = "verified"


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class _LocalCH:
    """The grants, the account directory and the persons' aliases on clickhouse-local;
    records each statement."""

    def __init__(
        self, grants: list[_Grant], accounts: list[_Account], aliases: list[_Alias]
    ) -> None:
        self.grants = grants
        self.accounts = accounts
        self.aliases = aliases
        self.statements: list[str] = []

    def setup(self) -> list[str]:
        grants = []
        for g in self.grants:
            at = f"'{_T0 + timedelta(seconds=g.seconds):%Y-%m-%d %H:%M:%S}'"
            grants.append(
                f"('{ORG}', {_quote(g.namespace)}, {_quote(g.subject)}, {_quote(g.role)}, {at}, "
                f"{_quote(g.granted_by)}, {at if g.revoked else 'NULL'}, 1, {_quote(g.status)})"
            )
        accounts = [
            f"('{ORG}', 'home-{a.handle}', {_quote(a.handle)}, {_quote(a.email)}, "
            f"{str(a.active).lower()}, {_quote('hash' if a.password else '')})"
            for a in self.accounts
        ]
        links = [
            f"({_quote(a.email)}, '{ORG}', 'home-{a.handle}', 1, 'admin', now64(3), 1)"
            for a in self.accounts
            if a.linked
        ]
        aliases = [
            f"('{ORG}', {_quote(a.person)}, {_quote(a.address)}, 'admin', {_quote(a.state)}, 1)"
            for a in self.aliases
        ]
        out = [
            ddl("namespace_grants"),
            ddl("namespaces"),
            ddl("sso_links"),
            ddl("person_aliases"),
            "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at, "
            f"granted_by, revoked_at, version, status) VALUES {', '.join(grants)}",
            "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, active, "
            f"password_hash) VALUES {', '.join(accounts)}",
        ]
        if links:
            out.append(
                "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, "
                f"linked_at, version) VALUES {', '.join(links)}"
            )
        if aliases:
            out.append(
                "INSERT INTO loom.person_aliases (org, person, address, origin, state, "
                f"version) VALUES {', '.join(aliases)}"
            )
        return out

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.statements.append(sql)
        rows = run(self.setup(), sql, params)
        for r in rows:  # typed as the driver returns them
            if "granted_at" in r:
                r["granted_at"] = datetime.fromisoformat(r["granted_at"])
            if r.get("pending_since"):
                r["pending_since"] = datetime.fromisoformat(r["pending_since"])
        return rows


def _world() -> _LocalCH:
    return _LocalCH(
        [
            # A row under a handle, and one under a verified email.
            _Grant("alice", "admin", 1),
            # Granted by a service account, which grants.list names by its `sa:` subject.
            _Grant("bob@example.com", "writer", 2, granted_by="sa:grants-bot"),
            # Rows under an unverified account's email and handle.
            _Grant("una@example.com", "viewer", 3),
            _Grant("ursa", "viewer", 4),
            # A password account whose email is linked: verified.
            _Grant("lin", "viewer", 5),
            # A deactivated account's email.
            _Grant("gone@example.com", "viewer", 6),
            # Revoked.
            _Grant("rev@example.com", "writer", 7, revoked=True),
            # A request not yet approved, and nothing active.
            _Grant("pat@example.com", "writer", 8, status="pending"),
            # One person's two rows: the newest names them, the highest role is theirs.
            _Grant("carol", "admin", 9),
            _Grant("carol@example.com", "viewer", 10),
            # Only another namespace's grant.
            _Grant("dave", "admin", 11, namespace="elsewhere"),
            _Grant("sa:bot", "viewer", 12),
            # A row under the handle of a person who proved an alias.
            _Grant("lee", "viewer", 13),
            # A row stored under an address before its person proved it as an alias: the
            # gate's grant map holds the alias, so it admits the person.
            _Grant("kim@old.example.com", "viewer", 14),
            # A person's row under the handle beside a newer, higher such row.
            _Grant("pia", "viewer", 15),
            _Grant("pia@old.example.com", "admin", 16),
            # The same beside an alias address beyond ASCII, which the gate's grant map does
            # not hold, so it admits nobody by the row.
            _Grant("noa", "viewer", 17),
            _Grant("noä@old.example.com", "admin", 18),
            # Such a row alone.
            _Grant("umä@old.example.com", "viewer", 19),
        ],
        [
            _Account("alice", "alice@example.com"),
            _Account("bob", "bob@example.com"),
            _Account("una", "una@example.com", password=True),
            _Account("ursa", "ursa@example.com", password=True),
            _Account("lin", "lin@example.com", password=True, linked=True),
            _Account("gone", "gone@example.com", active=False),
            _Account("rev", "rev@example.com"),
            _Account("pat", "pat@example.com"),
            _Account("carol", "carol@example.com"),
            _Account("dave", "dave@example.com"),
            _Account("lee", "lee@example.com"),
            _Account("kim", "kim@example.com"),
            _Account("ivy", "ivy@example.com"),
            _Account("pia", "pia@example.com"),
            _Account("noa", "noa@example.com"),
            _Account("uma", "uma@example.com"),
        ],
        [
            _Alias("lee", "lee@old.example.com"),
            _Alias("lee", "lee@pending.example.com", state="pending"),
            # An address another account holds ties nothing to lee.
            _Alias("lee", "bob@example.com"),
            _Alias("kim", "kim@old.example.com"),
            _Alias("ivy", "ivy@old.example.com"),
            _Alias("pia", "pia@old.example.com"),
            _Alias("noa", "noä@old.example.com"),
            _Alias("uma", "umä@old.example.com"),
        ],
    )


# Each spelling asked, and the (subject, role, status) it is answered, or None.
_FOLDS: dict[str, tuple[str, str, str] | None] = {
    "alice@example.com": ("alice", "admin", "active"),  # a handle's row, asked by email
    "Alice@Example.COM": ("alice", "admin", "active"),
    "alice": ("alice", "admin", "active"),
    "bob": ("bob@example.com", "writer", "active"),  # an email's row, asked by handle
    "BOB@example.com": ("bob@example.com", "writer", "active"),
    "una": None,  # an unverified email ties nothing
    "una@example.com": ("una@example.com", "viewer", "active"),
    "ursa@example.com": None,
    "ursa": ("ursa", "viewer", "active"),
    "lin@example.com": ("lin", "viewer", "active"),
    "gone": None,  # a deactivated account ties nothing
    "gone@example.com": ("gone@example.com", "viewer", "active"),
    "rev@example.com": None,
    "rev": None,
    "pat": ("pat@example.com", "writer", "pending"),
    "carol": ("carol@example.com", "admin", "active"),
    "carol@example.com": ("carol@example.com", "admin", "active"),
    "dave": None,
    "dave@example.com": None,
    "sa:bot": ("sa:bot", "viewer", "active"),
    "nobody@example.com": None,
    # A verified alias folds onto its person, as grants.create writes a grant to it for them.
    "lee@old.example.com": ("lee", "viewer", "active"),
    "LEE@Old.Example.com": ("lee", "viewer", "active"),
    "lee@example.com": ("lee", "viewer", "active"),
    "lee@pending.example.com": None,  # an alias not yet proved ties nothing
    # A row stored under an address its person proved later admits them, so it covers every
    # spelling of the person, the address itself included.
    "kim@old.example.com": ("kim@old.example.com", "viewer", "active"),
    "kim": ("kim@old.example.com", "viewer", "active"),
    "kim@example.com": ("kim@old.example.com", "viewer", "active"),
    # Beside a row under the handle, such a row sets the person's highest role.
    "pia": ("pia@old.example.com", "admin", "active"),
    "pia@old.example.com": ("pia@old.example.com", "admin", "active"),
    "pia@example.com": ("pia@old.example.com", "admin", "active"),
    # At an address beyond ASCII such a row sets nothing: the person's access is viewer.
    "noa": ("noa", "viewer", "active"),
    "noä@old.example.com": ("noa", "viewer", "active"),
    "noa@example.com": ("noa", "viewer", "active"),
    # And alone it covers no spelling of the person, the address itself included.
    "umä@old.example.com": None,
    "uma": None,
    "uma@example.com": None,
    "ivy@old.example.com": None,  # no grant yet
}
# Listed though the gate admits nobody by it, so no spelling is answered with it.
_UNREAD = "umä@old.example.com"


@_needs_ch
async def test_each_spelling_folds_onto_the_persons_live_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    out = await handle_grants_resolve(_resolve(*_FOLDS))

    answered = {
        r.asked: None if r.subject is None else (r.subject, r.role, r.status) for r in out.rows
    }
    assert answered == _FOLDS
    # The aliases at the emails sent and at the addresses granted on the namespace, the
    # admission of those found, the person each spelling folds onto, the grants folded.
    tie, admission, fold, grants = ch.statements
    assert "loom.person_aliases" in tie and "position(subject, '@')" in tie
    assert "SELECT DISTINCT tie_key" not in tie
    assert "SELECT DISTINCT owner_email, contact_email" in admission
    assert fold.startswith(_FOLD)
    assert "FROM loom.namespace_grants FINAL" in grants


@_needs_ch
async def test_a_grant_made_to_an_alias_address_is_found_by_that_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """grants.create writes a grant to a verified alias's address under the person's login
    handle (`aliases.canonical_subject`): the address, in any case, and the person's other
    spellings are answered with that row."""
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    stored = await aliases.canonical_subject(ORG, "ivy@old.example.com")
    assert stored == "ivy"
    ch.grants.append(_Grant(stored, "writer", 20))
    asked = ["ivy@old.example.com", "IVY@old.example.com", "ivy@example.com", "ivy"]

    out = await handle_grants_resolve(_resolve(*asked))

    assert [(r.asked, r.subject, r.role) for r in out.rows] == [(a, "ivy", "writer") for a in asked]


@_needs_ch
@pytest.mark.parametrize(("state", "people"), [("pending", 2), ("verified", 1)])
async def test_a_row_under_an_address_proved_later_lists_as_its_person(
    monkeypatch: pytest.MonkeyPatch, state: str, people: int
) -> None:
    """A row stored under an address before its person proved it as an alias lists and
    counts as that person once the alias ties them, as grants.revoke of the person reaches
    it, and the address resolves to the person's row the gate reads; while the alias is
    unproved the address is a person of its own."""
    ch = _LocalCH(
        [_Grant("kim@old.example.com", "viewer", 1), _Grant("kim", "writer", 2)],
        [_Account("kim", "kim@example.com")],
        [_Alias("kim", "kim@old.example.com", state=state)],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    listed = (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows
    held = await aliases.alias_holders(ORG, (), granted_on=[NS], fresh=False)
    counted = await grants_repo.member_count(ORG, [NS], held=held)
    (answer,) = (await handle_grants_resolve(_resolve("kim@old.example.com"))).rows

    if state == "verified":
        assert [(r.subject, r.role, r.also) for r in listed] == [
            ("kim", "writer", ["kim@old.example.com"])
        ]
        assert (answer.subject, answer.role) == ("kim", "writer")
    else:
        assert sorted((r.subject, r.role) for r in listed) == [
            ("kim", "writer"),
            ("kim@old.example.com", "viewer"),
        ]
        assert (answer.subject, answer.role) == ("kim@old.example.com", "viewer")
    assert counted == (people, 0)


@_needs_ch
async def test_a_covered_spelling_is_answered_the_row_grants_list_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    listed = {
        r.subject: r
        for r in (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows
    }
    out = await handle_grants_resolve(_resolve(*_FOLDS))

    for r in out.rows:
        if r.subject is None:
            continue
        row = listed[r.subject]
        assert (r.role, r.status, r.granted_at, r.granted_by) == (
            row.role,
            row.status,
            row.granted_at,
            row.granted_by,
        ), r.asked
    # Every listed person the gate admits by a row is covered by one of its spellings.
    assert {r.subject for r in out.rows if r.subject} == set(listed) - {_UNREAD}
    by_bot = {r.asked: r.granted_by for r in out.rows if r.subject == "bob@example.com"}
    assert by_bot == {"bob": "sa:grants-bot", "BOB@example.com": "sa:grants-bot"}
    assert listed["bob@example.com"].granted_by == "sa:grants-bot"


@_needs_ch
async def test_order_and_repeats_hold_over_the_real_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = ["bob", "nobody@example.com", "bob", "alice@example.com", "Bob"]

    out = await handle_grants_resolve(_resolve(*asked))

    assert [(r.asked, r.subject) for r in out.rows] == [
        ("bob", "bob@example.com"),
        ("nobody@example.com", None),
        ("bob", "bob@example.com"),
        ("alice@example.com", "alice"),
        ("Bob", "bob@example.com"),
    ]


@_needs_ch
async def test_five_hundred_spellings_are_four_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = [f"p{i:03d}-{'x' * 300}@example.com" for i in range(RESOLVE_MAX_SUBJECTS - 1)]

    out = await handle_grants_resolve(_resolve(*asked, "alice@example.com"))

    # The aliases, their admission, the fold and the grants, once each.
    assert len(out.rows) == 500 and len(ch.statements) == 4
    assert [r.subject for r in out.rows].count(None) == 499
    assert out.rows[-1].subject == "alice"


@_needs_ch
@pytest.mark.claim_cap  # the gate's grant map reads the rows
@pytest.mark.parametrize(
    ("address", "head", "role", "seconds"),
    [
        # The gate reads both rows: the person's highest role, named by the newest row.
        ("pia@old.example.com", "pia@old.example.com", "admin", 2),
        # Beyond ASCII the gate reads the handle's row alone.
        ("pïa@old.example.com", "pia", "viewer", 1),
    ],
)
async def test_a_row_under_an_alias_address_sets_the_role_where_the_gate_reads_it(
    monkeypatch: pytest.MonkeyPatch, address: str, head: str, role: str, seconds: int
) -> None:
    """A viewer grant under the handle beside a newer admin row stored under a verified
    alias's address: resolve answers, and grants.list lists, the role the gate admits the
    person at, the other row in `also`."""
    ch = _LocalCH(
        [_Grant("pia", "viewer", 1), _Grant(address, "admin", 2)],
        [_Account("pia", "pia@example.com")],
        [_Alias("pia", address)],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = ["pia", address, "pia@example.com"]

    out = await handle_grants_resolve(_resolve(*asked))
    listed = (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows
    held = await aliases.alias_holders(ORG, (), granted_on=[NS], fresh=False)

    assert [(r.asked, r.subject, r.role, r.status) for r in out.rows] == [
        (a, head, role, "active") for a in asked
    ]
    other = address if head == "pia" else "pia"
    assert [(r.subject, r.role, r.status, r.also) for r in listed] == [
        (head, role, "active", [other])
    ]
    assert out.rows[0].granted_at == listed[0].granted_at == _T0 + timedelta(seconds=seconds)
    assert await grants_repo.member_count(ORG, [NS], held=held) == (1, 0)
    assert (await grant_cache._read(ORG, "pia")).rank(NS) == grant_rank(role)


@_needs_ch
@pytest.mark.claim_cap  # the gate's grant map reads the rows
@pytest.mark.parametrize(
    ("address", "admitted"), [("kim@old.example.com", True), ("kïm@old.example.com", False)]
)
async def test_a_row_only_an_alias_ties_answers_as_the_gate_reads_it(
    monkeypatch: pytest.MonkeyPatch, address: str, admitted: bool
) -> None:
    """A row stored under a verified alias's address alone covers every spelling of the
    person, as the gate admits them by it; at an address beyond ASCII, which the gate's
    grant map does not hold, it covers none. Either way it lists as it is stored."""
    ch = _LocalCH(
        [_Grant(address, "viewer", 1)],
        [_Account("kim", "kim@example.com")],
        [_Alias("kim", address)],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = ["kim", address, "kim@example.com"]

    out = await handle_grants_resolve(_resolve(*asked))
    listed = (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows

    covered = address if admitted else None
    assert [(r.asked, r.subject) for r in out.rows] == [(a, covered) for a in asked]
    assert [(r.subject, r.role, r.also) for r in listed] == [(address, "viewer", [])]
    rank = (await grant_cache._read(ORG, "kim")).rank(NS) or 0
    assert rank == (grant_rank("viewer") if admitted else 0)


@_needs_ch
@pytest.mark.claim_cap  # the gate's grant map reads the row
async def test_an_ascii_address_only_a_verified_alias_ties_resolves_to_its_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `_PERSON_OF` names no person for an ASCII spelling that no account holds
    and a verified alias alone ties: the gate admits the alias's holder by the row under
    their handle, so the address, in any case, is answered with that row."""
    ch = _LocalCH(
        [_Grant("lee", "writer", 1)],
        [_Account("lee", "lee@example.com")],
        [_Alias("lee", "lee@old.example.com")],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = ["lee@old.example.com", "LEE@Old.Example.COM"]

    out = await handle_grants_resolve(_resolve(*asked))

    assert [(r.asked, r.subject, r.role, r.status) for r in out.rows] == [
        (a, "lee", "writer", "active") for a in asked
    ]
    assert (await grant_cache._read(ORG, "lee")).rank(NS) == grant_rank("writer")


@_needs_ch
async def test_an_email_two_accounts_verify_names_neither(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As `aliases.verified_ties` leaves such a spelling out: the person may be either.

    The row stored under it folds onto the least handle, as `grants.list` lists it, so
    `sam` is answered writer and `sue` null, though the gate admits both by that row: the
    gap the guide names, where a reconciler sends such a person's login handle."""
    ch = _LocalCH(
        [_Grant("desk@example.com", "writer", 1)],
        [_Account("sam", "desk@example.com"), _Account("sue", "desk@example.com")],
        [],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    out = await handle_grants_resolve(
        _resolve("desk@example.com", "DESK@example.com", "sam", "sue")
    )

    assert [(r.asked, r.subject, r.role) for r in out.rows] == [
        ("desk@example.com", None, None),
        ("DESK@example.com", None, None),
        ("sam", "desk@example.com", "writer"),
        ("sue", None, None),
    ]
    assert await aliases.verified_ties(ORG, ["desk@example.com"]) == {}
    # grants.create of the email writes under one of the handles, and the email is still
    # answered null after it.
    stored = await aliases.canonical_subject(ORG, "desk@example.com")
    assert stored in {"sam", "sue"}
    ch.grants.append(_Grant(stored, "viewer", 2))
    (again,) = (await handle_grants_resolve(_resolve("desk@example.com"))).rows
    assert again.subject is None


@_needs_ch
async def test_a_spelling_an_account_verifies_folds_onto_it_before_an_alias_holder() -> None:
    """Fails when an address that is one account's verified email and, in a stale map,
    another person's alias folds onto the alias holder: the gate admits the account by it."""
    ch = _LocalCH(
        [_Grant("both@example.com", "writer", 1), _Grant("abe", "viewer", 2)],
        [_Account("zoe", "both@example.com"), _Account("abe", "abe@example.com")],
        [],
    )
    held = {"both@example.com": "abe"}

    covers = await grants_repo.covering(
        ORG, NS, ["both@example.com", "zoe", "abe"], held=held, ch=ch
    )
    listed = await grants_repo.people_page(ORG, NS, after=None, limit=10, held=held, ch=ch)

    assert {s: (c.subject, c.role) for s, c in covers.items()} == {
        "both@example.com": ("both@example.com", "writer"),
        "zoe": ("both@example.com", "writer"),
        "abe": ("abe", "viewer"),
    }
    assert sorted((p.subject, p.role, list(p.also)) for p in listed) == [
        ("abe", "viewer", []),
        ("both@example.com", "writer", []),
    ]


async def test_the_postgres_map_takes_the_account_before_an_alias_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [{"owner_email": "zoe", "contact_email": "both@example.com"}]

    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    ties = await grants_repo._person_of(
        ORG,
        ["both@example.com", "old@example.com", "öld@example.com"],
        {"both@example.com": "abe", "old@example.com": "abe", "öld@example.com": "abe"},
    )
    # Only an alias address beyond ASCII is one whose rows the gate's grant map does not read.
    assert ties == {
        "both@example.com": grants_repo._Tie("zoe", stranded=False, shared=False),
        "old@example.com": grants_repo._Tie("abe", stranded=False, shared=False),
        "öld@example.com": grants_repo._Tie("abe", stranded=True, shared=False),
    }


@_needs_ch
@pytest.mark.claim_cap  # the gate's grant map reads the rows
async def test_each_persons_answer_ranks_as_the_gate_ranks_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when resolve answers a person active at a role the gate's grant map does not
    give them on the namespace, or answers no grant where it admits them, for every account
    of a namespace where no two accounts verify one email (that gap:
    `test_an_email_two_accounts_verify_names_neither`)."""
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    people = [a.handle for a in ch.accounts] + ["sa:bot"]

    out = await handle_grants_resolve(_resolve(*people))

    for person, r in zip(people, out.rows, strict=True):
        answered = grant_rank(r.role) if r.status == "active" else 0
        assert answered == ((await grant_cache._read(ORG, person)).rank(NS) or 0), person
