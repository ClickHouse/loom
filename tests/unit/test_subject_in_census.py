"""In an org other than its own a platform admin is `platform:<subject>`
(`principals.subject_in`, `actor_in`; docs/architecture/security.md, operators and
tenant content): its grants and aliases are read under that subject, and the rows it writes
name it as their actor, so a member of the org who shares the operator's handle lends it
no grant and never reads as the operator, nor the operator as the member.

The census fails on a grant or alias read passed a token's `.subject` straight, on an
`actor_for` call fed one outside `server/core/principals.py`, and on a
`getattr(<token>, "subject")` not listed below with why it is no grant read and no actor."""

from __future__ import annotations

import ast
import functools
from pathlib import Path
from typing import Any

import pytest

from server.auth import aliases, reach, sharing
from server.auth.jwt import AuthInfo
from server.core.principals import PLATFORM, actor_in, subject_in
from server.memory.app import provenance
from server.memory.app.search import trace
from server.operations.base import Role
from tests.unit.principals import acting_as

ORG, OPS = "acme", "ops"
ROOT = Path(__file__).resolve().parents[2]


def _token(*roles: Role, org: str = OPS, service_account: bool = False, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=fields.pop("subject", "kim@example.com"),
        org=org,
        namespaces=("*",),
        roles=roles,
        is_service_account=service_account,
        **fields,
    )


OPERATOR = _token(Role.PLATFORM_ADMIN)


@pytest.mark.parametrize(
    ("auth", "org", "subject", "actor"),
    [
        (OPERATOR, ORG, "platform:kim@example.com", "platform:kim@example.com"),
        (OPERATOR, OPS, "kim@example.com", "human:kim@example.com"),
        (
            _token(Role.PLATFORM_ADMIN, service_account=True, subject="sa:ops"),
            ORG,
            "platform:sa:ops",
            "platform:sa:ops",
        ),
        (_token(Role.WRITER), ORG, "kim@example.com", "human:kim@example.com"),
        (
            _token(Role.WRITER, service_account=True),
            ORG,
            "kim@example.com",
            "process:kim@example.com",
        ),
        # A platform admin it does not wield (scoped, acting for a subject) is no operator.
        (
            _token(Role.PLATFORM_ADMIN, ns_roles=(("shop", "admin"),)),
            ORG,
            "kim@example.com",
            "human:kim@example.com",
        ),
        (
            _token(Role.PLATFORM_ADMIN, org="*", impersonated_by="gateway"),
            ORG,
            "kim@example.com",
            "human:kim@example.com",
        ),
    ],
)
def test_who_a_token_is_in_an_org(auth: AuthInfo, org: str, subject: str, actor: str) -> None:
    assert subject_in(auth, org) == subject
    assert actor_in(auth, org) == actor


def test_the_rows_an_operator_writes_in_another_org_name_it() -> None:
    """`writer_actor` reads the org of the request's reach, so a write in another org names
    the operator, and one in its own org names the person."""
    with acting_as(OPERATOR):
        with reach.bound(reach.for_token(OPERATOR, ORG)):
            assert provenance.writer_actor() == f"{PLATFORM}kim@example.com"
        with reach.bound(reach.for_token(OPERATOR, OPS)):
            assert provenance.writer_actor() == "human:kim@example.com"


def test_a_self_service_op_and_a_task_poster_name_the_operator_in_another_org() -> None:
    """Fails when the caller a self-service op (`namespace.register`, `namespace.leave`,
    `collection.create`, `namespace.restore`) acts as, the poster a task op matches
    (`task.list` posted by me, `task.get`, `task.cancel`, the poster's watch), the
    subject a pause of an assigned source is held to, the subject a declassify role is
    checked for, or the key of a duplicate check's remembered answers, is the member who
    shares the operator's handle."""
    from server.code.app import coverage_watch
    from server.identity.app.namespace import resolve_subject
    from server.knowledge.app import assigned_sources
    from server.memory.app import declassify
    from server.tasks.app import common, trust
    from server.tracker.app import dupcheck

    with acting_as(OPERATOR):
        for spelled_in in (
            resolve_subject,
            common._caller_subject,
            common._poster_cursor_subject,
            trust._token_subject,
            coverage_watch._caller_subject,
            assigned_sources._registrant,
            declassify._subject,
        ):
            assert spelled_in(ORG) == "platform:kim@example.com", spelled_in
            assert spelled_in(OPS) == "kim@example.com", spelled_in
        assert dupcheck._recent_scope(ORG, "code-a")[1] == "platform:kim@example.com"


async def test_an_operator_labels_an_answer_as_itself_in_another_org() -> None:
    """Fails when an operator's label of an answer in another org is filed under the member
    who shares its handle, or reads the org's directory for that member."""
    from server.assistant.app import feedback

    labeler = await feedback.labeler_of(OPERATOR, ORG)
    assert (labeler.key, labeler.user_id, labeler.actor) == ("platform:kim@example.com",) * 3


async def test_an_operator_holds_no_members_grant_principal_or_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member `kim@example.com` of acme is tied to `kim@corp.example`: the operator who
    shares the handle holds neither spelling there, as a grant principal or a reader."""
    asked: list[tuple[str, str]] = []

    async def subject_aliases(org: str, subject: str, **_k: Any) -> list[str]:
        asked.append((org, subject))
        return [subject, "kim@corp.example"]

    monkeypatch.setattr(aliases, "subject_aliases", subject_aliases)
    monkeypatch.setattr(sharing, "_held_by", lambda *_a: pytest.fail("a member's grants read"))
    assert await sharing.principals(OPERATOR, ORG) == ["platform:kim@example.com"]
    with acting_as(OPERATOR):
        assert await trace.reader_actors(ORG, "platform:kim@example.com") == [
            "platform:kim@example.com"
        ]
        assert await trace.reader_actors(OPS, "human:kim@example.com") == [
            "human:kim@example.com",
            "human:kim@corp.example",
        ]
    assert asked == [(OPS, "kim@example.com")]


async def test_an_operator_reads_and_owns_nothing_as_a_namesake_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In another org the request's reach names the operator `platform:<subject>` as the
    person read for and the reader of mirrored lists, and it owns no namespace there, not
    even one its handle owns; in its own org it is the person."""
    from server.auth import own_namespace
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    session = _token(Role.PLATFORM_ADMIN, session_id="sid", first_party=True)
    away, home = reach.for_token(session, ORG), reach.for_token(session, OPS)
    assert (away.person, away.reader) == ("platform:kim@example.com",) * 2
    assert (home.person, home.reader) == ("kim@example.com",) * 2
    named = "kim@example.com"  # a namespace named after its owner
    assert not await own_namespace.caller_owns(ORG, named, named, session)
    assert await own_namespace.caller_owns(OPS, named, named, session)


async def test_an_operators_actor_names_no_member_and_is_its_own_author() -> None:
    """An operator's actor names no member's subject (`subject_of`), so a caller that maps
    or re-prefixes a subject leaves it whole: `run.retract_credit` matches the operator's
    own labels. A reviewer's independence reads it whole (`author_of`), so the operator is
    no independent reviewer of what it wrote."""
    from server.identity.app.reviewers import independent
    from server.memory.domain import trust
    from server.tasks.app import run

    actor = "platform:kim@example.com"
    assert trust.subject_of(actor) == ""
    assert trust.author_of(actor) == actor
    assert trust.author_of("human:kim@example.com") == "kim@example.com"
    assert not independent({actor}, {trust.author_of(actor)})
    with acting_as(OPERATOR), reach.bound(reach.for_token(OPERATOR, ORG)):
        assert await run._caller_actors(ORG) == [actor] == [provenance.label_actor()]


# ---- the census -------------------------------------------------------------------------------

# The reads of a subject's grants, aliases and spellings in an org.
GRANT_READS = frozenset(
    {
        "_cached_grants",
        "_held_by",
        "_lookup_grant",
        "alias_holders",
        "aliases_of",
        "canonical_subject",
        "direct_roles",
        "find_active_grant",
        "grant_map",
        "grant_role_for",
        "granted",
        "groups_of",
        "inheriting_creator",
        "login_handle",
        "lowered_aliases",
        "member_value",
        "ranked_live_grants",
        "read_aliases",
        "read_grant_role",
        "read_inheriting_creator",
        "resolve_reader",
        "spellings",
        "stored_spellings",
        "subject_aliases",
        "verified_owner",
        "verified_spellings",
        "verified_tie",
        "verified_ties",
    }
)
# The names a token goes by where a census site reads its subject.
TOKEN_NAMES = frozenset(
    {"a", "auth", "bearer", "caller", "claims", "info", "parent", "person", "principal", "token"}
)
# Each `getattr(<token>, "subject")` under server/, by file and enclosing function, with
# how many it holds and why it is no grant read and no row's actor in the org.
SUBJECT_GETATTRS: dict[str, tuple[int, str]] = {
    "server/code/app/reach.py::code_reach": (
        1,
        "the key of the request's memo; the reads go through the gate, which spells it",
    ),
    "server/code/app/repos.py::_repo_directory_state": (
        2,
        "the subject `_spellings` reads, which spells the token's own as it acts in each org",
    ),
    "server/core/ratelimit.py::caller_credential": (1, "the credential a bucket is keyed on"),
    "server/core/ratelimit.py::caller_slot": (1, "the rate-limit slot of the token"),
    "server/identity/app/caller_home.py::search_home": (
        1,
        "picks a home by name among namespaces the gate already admitted",
    ),
    "server/identity/app/caller_home.py::first_home": (
        1,
        "picks a home by name among namespaces the gate already admitted",
    ),
    "server/identity/app/caller_home.py::home_subject": (
        1,
        "the subject a personal namespace is named for, in the token's own org",
    ),
    "server/identity/app/namespace_autoregister.py::maybe_autoregister": (
        1,
        "only whether the token names a subject at all",
    ),
    "server/observability/consumer.py::subject_class": (1, "a person or a program, for metrics"),
    "server/observability/ledger.py::_current_subject": (
        1,
        "the ledger's subject column: the token's credential, beside `impersonated_by`",
    ),
    "server/tasks/app/run_visibility.py::_memo": (1, "the key of the request's memo"),
    "server/transport/mcp_auth.py::_not_accessible_result": (
        1,
        "names the token's subject in its own refusal",
    ),
    "server/transport/mcp_call.py::_address_away": (
        1,
        "picks a home by name among namespaces the gate already admitted",
    ),
    "server/transport/mcp_ledger.py::_emit_token_refusal": (
        1,
        "the ledger's subject column of a refused token",
    ),
    "server/transport/mcp_outcome.py::_span_identity": (
        1,
        "the trace span's user, the token's subject as transport/http.py tags it",
    ),
    "server/transport/mcp_runs.py::subject_of": (1, "the key of the caller's MCP session"),
}


def _token_subject(node: ast.expr) -> bool:
    """`<token>.subject`, `<x>.<token>.subject` or `current_auth().subject`."""
    if not (isinstance(node, ast.Attribute) and node.attr == "subject"):
        return False
    owner = node.value
    if isinstance(owner, ast.Name):
        return owner.id in TOKEN_NAMES
    if isinstance(owner, ast.Attribute):
        return owner.attr in TOKEN_NAMES
    return (
        isinstance(owner, ast.Call)
        and isinstance(owner.func, ast.Name)
        and owner.func.id == "current_auth"
    )


@functools.cache
def _census() -> tuple[list[str], dict[str, int]]:
    """(the grant reads and `actor_for` calls fed a token's subject, as `file::function:
    line`; the `getattr(<x>, "subject")` sites counted by file and function)."""
    straight: list[str] = []
    getattrs: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "subject" not in text:
            continue
        rel = path.relative_to(ROOT).as_posix()

        def visit(node: ast.AST, where: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                where = node.name
            if isinstance(node, ast.Call):
                func = node.func
                name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                sent = [*node.args, *(k.value for k in node.keywords)]
                fed = any(_token_subject(a) for a in sent)
                if fed and (
                    name in GRANT_READS
                    or (name == "actor_for" and rel != "server/core/principals.py")
                ):
                    straight.append(f"{rel}::{where}:{node.lineno} {name}")
                if (
                    name == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "subject"
                ):
                    key = f"{rel}::{where}"
                    getattrs[key] = getattrs.get(key, 0) + 1
            for child in ast.iter_child_nodes(node):
                visit(child, where)

        visit(ast.parse(text), "<module>")
    return straight, getattrs


def test_no_grant_read_or_actor_takes_a_tokens_subject_straight() -> None:
    """Fails on `grant_map(org, auth.subject)` and its kin, and `actor_for(auth.subject,
    ...)` outside principals.py: pass `subject_in(auth, org)`, or write the actor with
    `actor_in(auth, org)`, so an operator in another org is never read as, or written
    as, a member who shares its handle."""
    straight, _ = _census()
    assert not straight, f"a token's subject passed straight: {straight}"


def test_every_getattr_of_a_tokens_subject_is_listed() -> None:
    """Fails on an unlisted `getattr(<x>, "subject")`, the spelling that hides a token's
    subject from the check above, and on a listed site that is gone or changed count."""
    _, found = _census()
    listed = {k: n for k, (n, _why) in SUBJECT_GETATTRS.items()}
    assert found == listed, (
        f"unlisted or changed: { {k: n for k, n in found.items() if listed.get(k) != n} }; "
        f"gone: {sorted(set(listed) - set(found))}"
    )
