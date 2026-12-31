"""`aliases.held_by_loom_principal`: whether an address names a Loom principal, so a
person erasure keeps the receipts and ledger rows naming it for a user erasure. Over real
tables in clickhouse-local.

True for an account whose handle the address is (verified or not, active or not), an
account whose verified contact email it is, a grant under it (revoked too), and a
request row of either ledger stream whose subject it is with no `impersonated_by` (a
user token's own read). False for an unverified contact email, a trusted caller's
acting-for row, a row of another kind, and an address nothing names. Every branch folds
the column and the address with `lowerUTF8`, so a non-ASCII capital matches as the erasure
predicates match it, one Python's `str.lower()` keeps (`NEWER_CAPITAL`) included. Under the
Postgres authority the names the heads read back are folded so: for the whole org in the
ledger's statement; for an administrator of some namespaces, the grant names in the counted
ledger statement bound to those namespaces, and the account names in a private statement of
their own.

A defect these fail on: a Loom user's receipts deleted by a person erasure because the
check missed one kind of principal, or a non-user kept because a trusted caller's
acting-for row was counted.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import aliases
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    NEWER_CAPITAL_LOWERED,
    LocalCH,
    assert_folds_apart,
    ddl,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "acme"


def _account(namespace: str, handle: str, contact: str, password_hash: str, active: int = 1) -> str:
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', '{namespace}', '{handle}', '{contact}', '{password_hash}', {active},"
        " now(), now())"
    )


def _grant(namespace: str, subject: str, *, revoked: bool = False) -> str:
    revoked_at = "now()" if revoked else "NULL"
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, revoked_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{subject}', 'reader', 'active', now(), 'admin',"
        f" {revoked_at}, 1)"
    )


def _event(table: str, subject: str, *, impersonated_by: str = "", kind: str = "request") -> str:
    operation = "memory.ask.consistency" if kind == "verdict" else "memory.search"
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, operation, subject,"
        f" impersonated_by, kind) VALUES ('{ORG}', 'n', '-', '{operation}', '{subject}',"
        f" '{impersonated_by}', '{kind}')"
    )


SETUP = (
    ddl("namespaces"),
    ddl("sso_links"),
    ddl("namespace_grants"),
    ddl("agent_events"),
    ddl("agent_events_private"),
    # A password account whose handle is its address, linked by nobody.
    _account("p1", "p1@example.com", "", "argon2-hash"),
    # An auto-registered owner row: the token subject as handle, no contact email.
    _account("p2-notes", "p2@example.com", "", ""),
    # A deactivated account.
    _account("gone", "gone@example.com", "", "", active=0),
    # An SSO account: its contact email is verified.
    _account("u-sso", "u-sso", "sso@example.com", ""),
    # A password account linked to its contact email.
    _account("linked", "linked", "linked@example.com", "argon2-hash"),
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    f" VALUES ('linked@example.com', '{ORG}', 'linked', 1, 'op', now(), 1)",
    # A self-signup that typed someone else's address: unverified.
    _account("mallory", "mallory", "victim@example.com", "argon2-hash"),
    # Grants only, live and revoked.
    _grant("team", "grantee@example.com"),
    _grant("team", "revoked@example.com", revoked=True),
    # A user token's own reads, one in each stream.
    _event("agent_events", "token@example.com"),
    _event("agent_events_private", "marked@example.com"),
    # A trusted caller acting for a non-user, and the deferred verdict of that call.
    _event("agent_events", "named@example.com", impersonated_by="tc"),
    _event("agent_events", "named@example.com", kind="verdict"),
    # A non-ASCII capital in every branch.
    _account("upper", "ÄBC@example.com", "", "argon2-hash"),
    _grant("team", "ÖG@example.com"),
    _event("agent_events", "ÜR@example.com"),
    # A capital Python keeps and lowerUTF8 lowers, in every branch.
    _account("newer", f"{NEWER_CAPITAL}mile@example.com", "", "argon2-hash"),
    _account("u-newer", "u-newer", f"{NEWER_CAPITAL}sso@example.com", ""),
    _grant("team", f"{NEWER_CAPITAL}g@example.com"),
    _event("agent_events", f"{NEWER_CAPITAL}r@example.com"),
    # Several rows naming one address.
    _account("many-1", "many@example.com", "", ""),
    _account("many-2", "many@example.com", "", ""),
    _grant("team", "many@example.com"),
    _event("agent_events", "many@example.com"),
)


@pytest.fixture
def ch() -> LocalCH:
    return LocalCH(*SETUP)


@pytest.mark.parametrize(
    "email",
    [
        "p1@example.com",
        "P1@Example.COM",
        "p2@example.com",
        "gone@example.com",
        "sso@example.com",
        "linked@example.com",
        "grantee@example.com",
        "revoked@example.com",
        "token@example.com",
        "marked@example.com",
        "äbc@example.com",
        "ög@example.com",
        "ür@example.com",
    ],
)
async def test_a_loom_principal_is_held(ch: LocalCH, email: str) -> None:
    assert await aliases.held_by_loom_principal(ORG, email, ch=ch) is True


@pytest.mark.parametrize(
    "email",
    [
        f"{NEWER_CAPITAL}MILE@Example.com",
        f"{NEWER_CAPITAL}sso@example.com",
        f"{NEWER_CAPITAL}g@example.com",
        f"{NEWER_CAPITAL}r@example.com",
    ],
    ids=["handle", "verified email", "grant", "ledger"],
)
async def test_a_loom_principal_whose_address_holds_a_capital_python_keeps_is_held(
    ch: LocalCH, email: str
) -> None:
    """Fails when a branch compares the column folded with `lowerUTF8` with the address
    as Python lowered it: `lowerUTF8` lowers `NEWER_CAPITAL`, which `str.lower()` keeps,
    so the check answers false, and a person erasure takes the address as a spelling
    whose terms, folded on both sides, delete that Loom user's receipts and ledger rows."""
    assert_folds_apart()
    assert await aliases.held_by_loom_principal(ORG, email, ch=ch) is True


async def test_a_person_erasure_leaves_out_an_address_a_loom_account_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`speaker_saga._receipt_scope` binds as the person's spellings the addresses no Loom
    principal holds: the account's handle that starts with `NEWER_CAPITAL` stays out, and
    an address no principal holds goes in. Fails when the check misses the account."""
    from types import SimpleNamespace

    from server.core import ch as ch_mod
    from server.erasure.app import saga_steps, speaker_saga
    from server.erasure.domain.person_hash import person_hash
    from server.erasure.domain.speaker_match import HashedPerson
    from server.erasure.store import steps_ledgers

    assert_folds_apart()
    account, other = f"{NEWER_CAPITAL}mile@example.com", "nobody@example.com"

    async def no_mirrors(org: str, namespaces: list[str]) -> list[str]:
        return []

    async def values(org: str, namespaces: Any, **_: Any) -> list[str]:
        return [account, f"user:{account}", other]

    monkeypatch.setattr(ch_mod, "get_client", lambda: LocalCH(*SETUP))
    monkeypatch.setattr(saga_steps, "mirrors_of", no_mirrors)
    monkeypatch.setattr(steps_ledgers, "speaker_values", values)
    emails = frozenset(person_hash(ORG, "email", a) for a in (account, other))
    person = HashedPerson(ORG, emails, frozenset(), frozenset())
    scope = SimpleNamespace(namespaces=("n",))
    namespaces, spellings = await speaker_saga._receipt_scope(ORG, scope, person, {})  # type: ignore[arg-type]
    assert namespaces == ["n"]
    assert spellings == [other]


@pytest.mark.parametrize(
    "email",
    ["victim@example.com", "named@example.com", "nobody@example.com"],
)
async def test_a_person_no_principal_holds_is_not(ch: LocalCH, email: str) -> None:
    assert await aliases.held_by_loom_principal(ORG, email, ch=ch) is False


async def test_another_orgs_rows_hold_nothing(ch: LocalCH) -> None:
    assert await aliases.held_by_loom_principal("other", "p1@example.com", ch=ch) is False


async def test_many_matching_rows_answer_one_row(ch: LocalCH) -> None:
    seen: list[Any] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            seen.append(rows)
            return rows

    assert await aliases.held_by_loom_principal(ORG, "many@example.com", ch=_Counting(*SETUP))
    assert [len(rows) for rows in seen] == [1]


async def test_an_unreadable_store_raises() -> None:
    class _Down:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            raise RuntimeError("store down")

    with pytest.raises(RuntimeError):
        await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=_Down())


async def test_the_read_takes_the_ddl_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A false answer reads the org's whole ledger, so the read deadline would fail it on a
    large org and the step would retry forever."""
    from server.core import ch as ch_mod

    seen: list[float] = []

    class _Timed:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            seen.append(ch_mod.class_timeout_s("read"))
            return []

    monkeypatch.setattr(ch_mod.settings, "ch_timeout_read_s", 30)
    monkeypatch.setattr(ch_mod.settings, "ch_timeout_ddl_s", 900)
    assert await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=_Timed()) is False
    assert seen == [900]


# The Postgres grant head: (org, subject) of each row, of any status.
_HEAD = (
    (ORG, "Head@Example.com"),
    (ORG, "ÄH@example.com"),
    (ORG, f"{NEWER_CAPITAL_LOWERED}g@example.com"),
    ("other", "elsewhere@example.com"),
)
# The registry's head with the links': (org, handle, contact email, verified) of each
# account. The ClickHouse links stopped at their copy: `linked` was unlinked since and
# `late` linked since, and `mallory`'s contact email was never verified.
_ACCOUNTS = (
    (ORG, "p1@example.com", "", False),
    (ORG, "u-sso", "sso@example.com", True),
    (ORG, "linked", "linked@example.com", False),
    (ORG, "late", "late@example.com", True),
    (ORG, "mallory", "victim@example.com", False),
    (ORG, "ÄBC@example.com", "", False),
    # The letter `lowerUTF8` lowers `NEWER_CAPITAL` to, in a handle, a verified contact
    # email and one never verified.
    (ORG, f"{NEWER_CAPITAL_LOWERED}mile@example.com", "", False),
    (ORG, "u-old", f"{NEWER_CAPITAL_LOWERED}sso@example.com", True),
    (ORG, "old-mallory", f"{NEWER_CAPITAL_LOWERED}victim@example.com", False),
)


@pytest.fixture
def pg_head(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres as the authority, its grant head holding `_HEAD` and its registry and links
    `_ACCOUNTS`, answering each statement as Postgres does (lower() on a "C" column folds
    ASCII letters alone, and a text with another character is read back); the statements
    sent, in order."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants

    sent: list[str] = []
    ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

    def read_back(text: str, lowered: str) -> bool:
        return text.translate(ascii_lower) == lowered or not text.isascii()

    async def fetch_rows(sql: str, org: str, lowered: str, *_: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        if "loom.namespace_grants" in sql:
            return [{"subject": s} for o, s in _HEAD if o == org and read_back(s, lowered)]
        assert "FROM loom.namespaces AS n" in sql and "loom.sso_links" in sql
        return [
            {"owner_email": handle, "contact_email": contact, "verified": verified}
            for o, handle, contact, verified in _ACCOUNTS
            if o == org
            and (read_back(handle, lowered) or (contact and read_back(contact, lowered)))
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    return sent


@pytest.mark.parametrize("email", ["head@example.com", "HEAD@example.com", "äh@example.com"])
async def test_postgres_reads_a_grant_from_the_head_alone(
    ch: LocalCH, pg_head: list[str], email: str
) -> None:
    """A grant written after the head's copy is in Postgres alone: it holds the address,
    and no statement is sent to ClickHouse."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    assert await aliases.held_by_loom_principal(ORG, email, ch=_Counting(*SETUP)) is True
    assert sent == [] and len(pg_head) == 1


async def test_postgres_leaves_the_frozen_clickhouse_grants_out(
    ch: LocalCH, pg_head: list[str]
) -> None:
    """The ClickHouse grants stopped at the head's copy: a row only they hold holds nothing,
    while the directory and the ledger still count."""
    assert await aliases.held_by_loom_principal(ORG, "grantee@example.com", ch=ch) is False
    assert await aliases.held_by_loom_principal(ORG, "elsewhere@example.com", ch=ch) is False
    assert await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=ch) is True
    assert await aliases.held_by_loom_principal(ORG, "token@example.com", ch=ch) is True


@pytest.mark.parametrize(
    "email,held",
    [
        ("p1@example.com", True),
        ("sso@example.com", True),
        ("late@example.com", True),
        ("äbc@example.com", True),
        ("linked@example.com", False),
        ("victim@example.com", False),
    ],
)
async def test_postgres_reads_the_accounts_and_their_links_from_the_heads(
    pg_head: list[str], email: str, held: bool
) -> None:
    """A link made or dropped after the copy is in Postgres alone, so the frozen ClickHouse
    links verify nothing, and ClickHouse is asked for the ledger alone."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    assert await aliases.held_by_loom_principal(ORG, email, ch=_Counting(*SETUP)) is held
    assert len(pg_head) == 2
    assert all("loom.namespaces" not in sql and "loom.sso_links" not in sql for sql in sent)


@pytest.mark.parametrize(
    "email,held",
    [
        (f"{NEWER_CAPITAL}MILE@Example.com", True),
        (f"{NEWER_CAPITAL}sso@example.com", True),
        (f"{NEWER_CAPITAL}g@example.com", True),
        (f"{NEWER_CAPITAL}victim@example.com", False),
    ],
    ids=["handle", "verified email", "grant", "unverified email"],
)
async def test_postgres_holds_an_address_a_head_name_folds_onto_with_lowerutf8(
    pg_head: list[str], email: str, held: bool
) -> None:
    """The heads store a name with U+019B, which `lowerUTF8` lowers U+A7DC to and
    `str.lower()` does not: the person terms fold an address with U+A7DC onto that name, so
    the check holds it too, folding the names the heads read back with `lowerUTF8`. Fails
    when the heads' names are compared by `str.lower()` alone: the check answers false, and
    a person erasure's terms take that Loom user's receipts and ledger rows."""
    assert_folds_apart()
    assert await aliases.held_by_loom_principal(ORG, email, ch=LocalCH(*SETUP)) is held


@pytest.mark.parametrize(
    "email,held",
    [
        (f"{NEWER_CAPITAL}MILE@Example.com", True),
        (f"{NEWER_CAPITAL}sso@example.com", True),
        (f"{NEWER_CAPITAL}victim@example.com", False),
    ],
    ids=["handle", "verified email", "unverified email"],
)
async def test_postgres_an_administrators_check_folds_the_account_names_read_back(
    pg_head: list[str], email: str, held: bool
) -> None:
    """An administrator's check reads the accounts as for the whole org: an account the
    heads store with U+019B holds an address spelled with U+A7DC. Fails when the names
    `_account_candidates` reads back are compared by `str.lower()` alone."""
    assert_folds_apart()
    check = aliases.held_by_loom_principal(ORG, email, namespaces=["n"], ch=LocalCH(*SETUP))
    assert await check is held


async def test_postgres_refuses_before_the_links_copy_has_passed(
    pg_head: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command run beside a booting server would find no link, and count a person whose
    email only a link verifies as no Loom principal."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg_grants

    async def open_steps(steps: Any) -> list[str]:
        return list(steps)

    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP})
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    with pytest.raises(mode_steps.StepOpen, match=pg_sso_links.STEP):
        await aliases.held_by_loom_principal(ORG, "late@example.com")
    assert len(pg_head) == 1  # the grants head alone


async def test_postgres_refuses_before_the_grants_copy_has_passed(
    pg_head: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boot copies the grants after the links: a command run beside a boot stopped
    between the two would miss a grant not copied yet, and count its holder as no Loom
    principal. Once the step is recorded the check reads the head."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg_grants

    still_open = [pg_grants.STEP]

    async def open_steps(steps: Any) -> list[str]:
        return [s for s in steps if s in still_open]

    monkeypatch.setattr(mode_steps, "_passed", {pg_sso_links.STEP})
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    with pytest.raises(mode_steps.StepOpen, match=pg_grants.STEP):
        await aliases.held_by_loom_principal(ORG, "head@example.com")
    assert pg_head == []
    still_open.clear()
    assert await aliases.held_by_loom_principal(ORG, "head@example.com") is True
    assert len(pg_head) == 1


async def test_postgres_an_unreadable_head_raises(
    ch: LocalCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants

    async def down(*_: Any) -> Any:
        raise RuntimeError("head down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", down)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    with pytest.raises(RuntimeError, match="head down"):
        await aliases.held_by_loom_principal(ORG, "p1@example.com", ch=ch)


# An administrator of `n` asks of it alone: the ledger row and the grant of `team`
# hold nothing for it, and an account holds as for the whole org.
@pytest.mark.parametrize(
    ("email", "namespaces", "held"),
    [
        ("token@example.com", ["n"], True),
        ("token@example.com", ["team"], False),
        ("marked@example.com", ["n", "team"], True),
        ("grantee@example.com", ["team"], True),
        ("grantee@example.com", ["n"], False),
        ("ög@example.com", ["team"], True),
        ("p1@example.com", ["team"], True),
        ("sso@example.com", ["n"], True),
        ("victim@example.com", ["n", "team"], False),
        ("named@example.com", ["n"], False),
        ("token@example.com", [], False),
    ],
)
async def test_an_administrators_check_reads_its_namespaces_and_the_accounts(
    ch: LocalCH, email: str, namespaces: list[str], held: bool
) -> None:
    assert await aliases.held_by_loom_principal(ORG, email, namespaces=namespaces, ch=ch) is held


async def test_an_administrators_check_binds_its_counted_read_to_its_namespaces(
    ch: LocalCH,
) -> None:
    """The grants and the ledger are read in one statement bound to the namespaces, and the
    accounts in a second only when neither holds the address."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    client = _Counting(*SETUP)
    assert await aliases.held_by_loom_principal(
        ORG, "token@example.com", namespaces=["n"], ch=client
    )
    assert len(sent) == 1 and sent[0].count("namespace IN {ns:Array(String)}") == 2
    assert "loom.namespaces" not in sent[0]
    sent.clear()
    assert await aliases.held_by_loom_principal(ORG, "p1@example.com", namespaces=["n"], ch=client)
    assert len(sent) == 2 and "loom.namespaces FINAL" in sent[1]


# The grant head with each row's namespace: (org, namespace, subject), with the letter
# `lowerUTF8` lowers `NEWER_CAPITAL` to in a grant on each namespace.
_HEAD_GRANTS = (
    (ORG, "sales", "Head@Example.com"),
    (ORG, "hr", "hr@example.com"),
    (ORG, "sales", f"{NEWER_CAPITAL_LOWERED}g-sales@example.com"),
    (ORG, "hr", f"{NEWER_CAPITAL_LOWERED}g-hr@example.com"),
)


@pytest.fixture
def pg_bounded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    """Postgres as the authority, its grant head holding `_HEAD_GRANTS` and its registry
    `_ACCOUNTS`, answering each statement as Postgres does (lower() on a "C" column folds
    ASCII letters alone, and a text with another character is read back); each statement
    noted as the pool notes one on the request's work, and sent, with its arguments, in
    order."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants, request_work

    sent: list[tuple[str, tuple[Any, ...]]] = []
    ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

    def read_back(text: str, lowered: str) -> bool:
        return text.translate(ascii_lower) == lowered or not text.isascii()

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        sent.append((sql, args))
        org, lowered = args[0], args[1]
        if "loom.namespace_grants" in sql:
            within = args[2] if len(args) > 2 else None
            return [
                {"subject": s}
                for o, ns, s in _HEAD_GRANTS
                if o == org and read_back(s, lowered) and (within is None or ns in within)
            ]
        return [
            {"owner_email": handle, "contact_email": contact, "verified": verified}
            for o, handle, contact, verified in _ACCOUNTS
            if o == org
            and (read_back(handle, lowered) or (contact and read_back(contact, lowered)))
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    return sent


async def _in_request(read: Any) -> tuple[Any, int]:
    """`read` in an HTTP request, and the Postgres statements the request counts."""
    from server.core import request_work

    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        answer = await read()
    return answer, bag.pg_statements


@pytest.mark.parametrize(
    ("email", "held", "ledger_read"),
    [
        ("head@example.com", True, False),
        ("hr@example.com", False, True),
        ("p1@example.com", True, True),
        ("nobody@example.com", False, True),
    ],
)
async def test_postgres_an_administrators_check_reads_its_grants_and_the_accounts_apart(
    ch: LocalCH,
    pg_bounded: list[tuple[str, tuple[Any, ...]]],
    email: str,
    held: bool,
    ledger_read: bool,
) -> None:
    """Fails when the check of an administrator of `sales` reads another namespace's grants,
    or when the accounts' head read counts on its request: the request counts the grant
    head's statement of `sales` alone, whatever the address and whoever holds an account."""
    sent: list[str] = []

    class _Counting(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    answer, counted = await _in_request(
        lambda: aliases.held_by_loom_principal(
            ORG, email, namespaces=["sales"], ch=_Counting(*SETUP)
        )
    )
    assert answer is held and counted == 1
    grants = pg_bounded[0]
    assert "namespace = ANY($3::text[])" in grants[0] and grants[1][2] == ["sales"]
    assert bool(sent) is ledger_read
    assert all("loom.namespaces" not in sql and "namespace_grants" not in sql for sql in sent)


@pytest.mark.parametrize(
    ("email", "held"),
    [
        (f"{NEWER_CAPITAL}G-Sales@example.com", True),
        (f"{NEWER_CAPITAL}g-hr@example.com", False),
    ],
    ids=["grant on the namespace", "grant on another namespace"],
)
async def test_postgres_an_administrators_check_folds_its_grant_names_read_back(
    pg_bounded: list[tuple[str, tuple[Any, ...]]], email: str, held: bool
) -> None:
    """The grant head stores a subject with U+019B, which `lowerUTF8` lowers U+A7DC to and
    `str.lower()` does not: an administrator of `sales` holds an address spelled with
    U+A7DC by the grant on `sales`, folded with `lowerUTF8` in the statement bound to its
    namespaces, and not by the same grant on `hr`, which it does not read. Fails when the
    grant names read back are compared by `str.lower()` alone: a namespace admin's export
    does not take the grantee for the person's Loom user, and leaves out the receipts filed
    under that user's id."""
    assert_folds_apart()
    check = aliases.held_by_loom_principal(ORG, email, namespaces=["sales"], ch=LocalCH(*SETUP))
    assert await check is held
