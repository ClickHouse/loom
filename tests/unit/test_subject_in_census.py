"""In an org other than its own a platform admin is `platform:<subject>`
(`principals.subject_in`, `actor_in`; docs/architecture/security.md, operators and
tenant content): its grants and aliases are read under that subject, and the rows it writes
name it as their actor, so a member of the org who shares the operator's handle lends it
no grant and never reads as the operator, nor the operator as the member.

The census fails on a grant or alias read passed a token's `.subject` straight, on an
`actor_for` call fed one outside `server/core/principals.py`, on a
`getattr(<token>, "subject")` not listed below with why it is no grant read and no actor,
and on a call of a person helper (`person_behind`, `token_person`, `reader_subject`,
`signed_in_subject`, `live_accounts_subject`) not listed below with what its person is
for."""

from __future__ import annotations

import ast
import functools
from pathlib import Path
from types import SimpleNamespace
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
# The operator's sign-in session, which reads mirrored lists as its person too.
SESSION = _token(Role.PLATFORM_ADMIN, session_id="sid", first_party=True)
AWAY = "platform:kim@example.com"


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


async def test_the_audit_rows_a_handler_writes_name_the_operator_in_another_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the audit row of a grant revoked under another spelling, or of a
    `memory.delete_version` left deferred, names the member who shares an operator's
    handle in another org; in its own org the operator is itself."""
    from server.identity.app import grants
    from server.memory.api.models_crud import MemoryDeleteVersionInput
    from server.memory.app import handlers
    from server.observability import audit

    actors: list[tuple[str, str, str]] = []

    async def emit(op: str, **kw: Any) -> None:
        actors.append((op, kw["org"], kw["actor"]))

    monkeypatch.setattr(audit, "emit", emit)
    with acting_as(OPERATOR):
        for org in (ORG, OPS):
            await grants.audit_stored_row("grants.revoke", org, "team", "ada", named="Ada")
            await handlers._audit_deferred(
                MemoryDeleteVersionInput(
                    org=org, namespace="team", agent="a", memory_key="k", version=1
                )
            )
    assert actors == [
        ("grants.revoke", ORG, AWAY),
        ("memory.delete_version", ORG, AWAY),
        ("grants.revoke", OPS, "kim@example.com"),
        ("memory.delete_version", OPS, "kim@example.com"),
    ]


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
    """In another org the operator is `platform:<subject>` as the person a request reads
    for: in its reach, as the label scope's person (`_person_context`, read with no alias of
    the member's), as the person its per-item reads and kept rows are made as
    (`person_read_as`), as the writer whose personal collection a write's label may leave
    out (`_person_writer`) and as the reader of mirrored lists. It owns no namespace there,
    not even one its handle owns. In its own org it is the person."""
    from server.auth import namespace_labels, own_namespace
    from server.memory.app import labels, run_reads
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    asked: list[tuple[str, str]] = []

    async def canonical_subject(org: str, address: str) -> str:
        asked.append((org, address))
        return address

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    away, home = reach.for_token(SESSION, ORG), reach.for_token(SESSION, OPS)
    assert (away.person, away.reader) == (AWAY, AWAY)
    assert (home.person, home.reader) == ("kim@example.com",) * 2
    # A root `--platform-admin` token is a person too, though no reader of mirrored lists.
    for token in (SESSION, OPERATOR):
        assert own_namespace.person_behind(token, ORG) == AWAY
        assert own_namespace.person_behind(token, OPS) == "kim@example.com"
        assert (await namespace_labels._person_context(ORG, token, away))[0] == AWAY
        assert (await namespace_labels._person_context(OPS, token, home))[0] == "kim@example.com"
        for org, person in ((ORG, AWAY), (OPS, "kim@example.com")):
            write = SimpleNamespace(principal=SimpleNamespace(rule="person"), auth=token, org=org)
            assert labels._person_writer(write) == person
    assert set(asked) == {(OPS, "kim@example.com")}  # no alias read in acme
    with acting_as(SESSION):
        for bound, person in ((away, AWAY), (home, "kim@example.com")):
            with reach.bound(bound):
                assert run_reads.person_read_as(SESSION) == person
    named = "kim@example.com"  # a namespace named after its owner
    assert not await own_namespace.caller_owns(ORG, named, named, SESSION)
    assert await own_namespace.caller_owns(OPS, named, named, SESSION)


async def test_a_row_kept_for_a_namesake_member_is_not_served_to_an_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key's version kept for acme's member `kim@example.com` is served, beside its
    shared version, only to that person (`labels.held_block_pair`): the operator who shares
    the handle is served the shared version in acme, and a kept row of its own handle at
    home."""
    from server.core import naming, per_item_scope
    from server.core.label_scope import LabelScope, kept_entry
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.app import labels
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    shadow, sets = naming.shadow_of("team"), frozenset({11})
    scope = LabelScope(
        targets=("team",), shadows={shadow: (11,)}, loaded={shadow: sets}, kept={shadow: sets}
    )

    def row(namespace: str, version: int, set_id: int, *entries: str) -> Any:
        return SimpleNamespace(
            namespace=namespace,
            version=version,
            label_set_id=set_id,
            input_namespaces=list(entries),
            reach_removed=[],
            actor="human:kim@example.com",
        )

    shared, kept = row("team", 1, 0), row(shadow, 2, 11, kept_entry("kim@example.com"))
    with acting_as(SESSION), per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        with reach.bound(reach.for_token(SESSION, ORG)):
            assert labels.request_person() == AWAY
            assert labels.held_block_pair([shared, kept], scope).served is shared
        with reach.bound(reach.for_token(SESSION, OPS)):
            assert labels.request_person() == "kim@example.com"
            assert labels.held_block_pair([shared, kept], scope).served is kept


async def test_an_operator_reads_no_publication_request_naming_a_namesake_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The open publication requests a request reads (`namespace_labels.requested`) are
    those naming the operator's `platform:` spelling in another org, never those naming
    the member who shares its handle; in its own org those naming its subject."""
    from server.auth import namespace_labels

    asked: list[tuple[str, str]] = []

    async def open_requests_for(org: str, subject: str) -> list[Any]:
        asked.append((org, subject))
        return []

    async def check(_org: str, _request: Any) -> bool:
        return True

    monkeypatch.setattr(namespace_labels, "open_requests_for", open_requests_for)
    monkeypatch.setattr(namespace_labels, "_request_check", check)
    with acting_as(OPERATOR):
        await namespace_labels.requested(ORG)
        await namespace_labels.requested(OPS)
    assert asked == [(ORG, AWAY), (OPS, "kim@example.com")]


async def test_an_operators_own_code_rows_are_those_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whose code rows are the operator's own in another org (`own_principals`): those
    naming its `platform:` spelling, read with no alias or personal token of the member
    who shares its handle."""
    from server.code.app import call_identity

    monkeypatch.setattr(call_identity, "subject_aliases", lambda *_a: pytest.fail("alias read"))
    monkeypatch.setattr(call_identity, "personal_tokens_of", lambda *_a: pytest.fail("tokens"))
    with acting_as(OPERATOR):
        own = await call_identity.own_principals(ORG)
    assert (own.subjects, own.actors) == ([AWAY], [AWAY])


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


async def test_an_operator_is_served_its_own_questions_not_a_namesake_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept question names its person and its poster as readers (`questions._readers`).
    In acme no identity of the operator's (`per_item.identities`, which task.list, task.get
    and task.pull read by) names member kim@example.com's kept question, and the question
    the operator asked is served to it by its poster reader alone. At home it is that
    member."""
    from server.settings import settings
    from server.tasks.app import per_item

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    members = {"readers": ["kim@example.com", per_item.poster_reader("kim@example.com")]}
    own = {"readers": ["lee@example.com", per_item.poster_reader(AWAY)]}
    with acting_as(SESSION):
        with reach.bound(reach.for_token(SESSION, ORG)):
            assert not per_item.reads(members)
            assert per_item.reads(own)
        with reach.bound(reach.for_token(SESSION, OPS)):
            assert per_item.reads(members)
            assert not per_item.reads(own)


async def test_an_operators_records_gaps_and_labels_name_it_in_another_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, in another org, the person a knowledge report, correction or removal
    request is written by (`record_writes.person`, `stamped`), a gap's asker
    (`token_person`) or a decision label's labeller (`labeller_of`) is the member who
    shares the operator's handle, or is read from that org's directory."""
    from server.knowledge.app import decision_labels, people, record_writes

    asked: list[tuple[str, str]] = []

    async def login_handle(org: str, subject: str, **_k: Any) -> str:
        asked.append((org, subject))
        return subject.lower()

    monkeypatch.setattr(aliases, "login_handle", login_handle)
    with acting_as(OPERATOR):
        assert people.token_person(ORG) == (AWAY, "")
        assert people.token_person(OPS) == ("kim@example.com", "")
        for org, person in ((ORG, AWAY), (OPS, "kim@example.com")):
            assert await record_writes.person(org) == person
            assert await decision_labels.labeller_of(org) == person
        with reach.bound(reach.for_token(OPERATOR, ORG)):
            row = record_writes.stamped({}, await record_writes.person(ORG))
    assert (row["actor"], row["written_by"]) == (AWAY, AWAY)
    assert set(asked) == {(OPS, "kim@example.com")}  # no directory read in acme


async def test_an_operator_keeps_no_private_notes_in_another_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an operator's private save in another org reads or makes a home for the
    member who shares its handle (`why_not`), when its reads there show that member's
    private notes (`_asker`), or when its team writes are cut against them
    (`session_person`)."""
    from server.memory.app import private_echo, private_notes
    from server.settings import settings

    async def ready() -> bool:
        return True

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(private_notes, "ready", ready)  # else `_asker` stops before the person
    monkeypatch.setattr(private_notes, "home_of", lambda *_a, **_k: pytest.fail("home read"))
    monkeypatch.setattr(
        private_notes, "ensure_personal_namespace", lambda *_a: pytest.fail("home made")
    )
    for provision in (True, False):
        assert await private_notes.why_not(OPERATOR, ORG, provision=provision) == ("operator", "")
    with acting_as(OPERATOR):
        assert await private_notes._asker(ORG, "team") is None
        assert private_echo.session_person(ORG) == ""
        assert private_echo.session_person(OPS) == "kim@example.com"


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
        "open_request_count",
        "open_requests_for",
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
# The person helpers. `person_behind` and `token_person` take the org, where an operator
# from another org is its `platform:` spelling (`principals.in_org`, `subject_in`);
# `reader_subject`, `signed_in_subject` and `live_accounts_subject` take none, and
# `reader_in` and `in_org` are their spelling in an org.
PERSON_HELPERS = frozenset(
    {
        "person_behind",
        "token_person",
        "reader_subject",
        "signed_in_subject",
        "live_accounts_subject",
    }
)
# Each call of a person helper under server/, by file and enclosing function, with how many
# it holds and what the person it reads is for; for a helper that takes no org, why the
# person needs no spelling in one.
PERSON_CALLS: dict[str, tuple[int, str]] = {
    "server/assistant/app/feedback.py::_person_of": (
        1,
        "an answer's labeler, after `labeler_of` answered an operator with its spelling",
    ),
    "server/assistant/app/runtime.py::answer_token": (
        1,
        "whether an answer's token reads as its creator; `delegate` mints it in the "
        "token's own org alone (`claims_org`)",
    ),
    "server/auth/context.py::principal_of": (
        2,
        "claims of the token's principal-set digest, which a store keys by org too: its "
        "reader, and only whether it carries `live_accounts`",
    ),
    "server/auth/namespace_labels.py::_person_context": (
        1,
        "the person entry a request reads as, its `platform:` spelling read in no directory",
    ),
    "server/auth/own_namespace.py::caller_owns": (
        1,
        "whose namespace it is; an operator in another org owns none and is refused first",
    ),
    "server/auth/own_namespace.py::creator_owns": (1, "only whether a person stands behind it"),
    "server/auth/own_namespace.py::person_behind": (
        1,
        "spelled in the org by `in_org` before it is answered",
    ),
    "server/auth/reader_identity.py::bot_name": (
        1,
        "only whether the token reads as a person; a bot's reads as none",
    ),
    "server/auth/reader_identity.py::live_accounts_subject": (
        1,
        "the person `live_accounts_subject` gives, whose own calls are listed here",
    ),
    "server/auth/reader_identity.py::reader_in": (1, "spelled in the org by `in_org`"),
    "server/auth/reader_identity.py::signed_in_subject": (
        1,
        "the person `signed_in_subject` gives, whose own calls are listed here",
    ),
    "server/code/app/call_identity.py::own_principals": (
        1,
        "whose aliases and personal tokens are own, after an operator was answered alone",
    ),
    "server/identity/app/me_service_accounts.py::me_personal_tokens_create": (
        1,
        "only whether a person's session asks; the token is minted in the session's org",
    ),
    "server/identity/app/namespace_autoregister.py::row_owner": (
        1,
        "a new namespace's owner, only for a token of the org (`claims_org`)",
    ),
    "server/identity/app/per_item_facts.py::request_facts": (
        1,
        "only whether a person stands behind the token",
    ),
    "server/knowledge/app/decision_labels.py::labeller_of": (
        1,
        "a decision label's labeller; `folded_person` keeps a `platform:` spelling",
    ),
    "server/knowledge/app/connected_accounts.py::own_subject": (
        1,
        "the person whose connected accounts the session drives, in the token's own org "
        "(`_subject_in_standing` answers `auth.org`)",
    ),
    "server/knowledge/app/connected_accounts.py::reading_subject": (
        1,
        "the creator whose connected accounts a live read reads, in the token's own org "
        "(`_subject_in_standing` answers `auth.org`)",
    ),
    "server/knowledge/app/gaps.py::record_miss": (1, "a gap's asker"),
    "server/knowledge/app/live_search.py::_refusal": (
        2,
        "only whether the token names a person; a live search serves the token's own org "
        "alone (`auth.org != org` refuses)",
    ),
    "server/knowledge/app/record_writes.py::person": (
        1,
        "the writer of a report, correction or removal request",
    ),
    "server/knowledge/app/source_access.py::_reader_reading_subject": (
        1,
        "only whether the token carries `live_accounts`; `reading_subject` answers its own "
        "org, which must be the plan's",
    ),
    "server/knowledge/app/source_access.py::could_present": (
        1,
        "only whether a person stands behind the token; `prepare` reads as `reader_in`",
    ),
    "server/knowledge/app/writes.py::_person_behind": (
        1,
        "only whether a person stands behind the writer",
    ),
    "server/live/app/broker.py::request_reach": (
        3,
        "whom a live leg checks a mirrored list for and reads connected accounts as; a live "
        "reach serves the token's own org alone (`_classify`, `fresh.verify`)",
    ),
    "server/live/app/sources.py::handle_approve": (
        1,
        "the approver whose connected account a golden check reads in the source's org, "
        "spelled there by `in_org`",
    ),
    "server/memory/app/labels.py::_person_writer": (
        1,
        "the writer whose personal collection a write's label may leave out",
    ),
    "server/memory/app/private_echo.py::session_person": (
        1,
        "whose private notes a team write is cut against, none for an operator",
    ),
    "server/memory/app/private_notes.py::_asker": (
        1,
        "whose private notes a read shows, none for an operator",
    ),
    "server/memory/app/private_notes.py::address": (1, "the person `why_not` admitted"),
    "server/memory/app/private_notes.py::head_line": (1, "names the person `_asker` found"),
    "server/memory/app/private_notes.py::why_not": (
        1,
        "whose home a private save goes to; an operator is refused before any home read",
    ),
    "server/memory/app/provenance.py::session_owner": (
        1,
        "a raw turn's owner, after an operator was answered with its actor",
    ),
    "server/memory/app/run_reads.py::claims_of": (
        1,
        "only whether a person stands behind the token, for the writer rule",
    ),
}


def _token_subject(node: ast.expr) -> bool:
    """`<token>.subject`, `<x>.<token>.subject` or `current_auth().subject`, also inside
    `str(...)` and on either side of an `or`."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_token_subject(v) for v in node.values)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and len(node.args) == 1
    ):
        return _token_subject(node.args[0])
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
def _census() -> tuple[list[str], dict[str, int], dict[str, int]]:
    """(the grant reads and `actor_for` calls fed a token's subject, as `file::function:
    line`; the `getattr(<x>, "subject")` sites and the person helper calls, each counted
    by file and function)."""
    straight: list[str] = []
    getattrs: dict[str, int] = {}
    people: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "subject" not in text and not any(h in text for h in PERSON_HELPERS):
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
                key = f"{rel}::{where}"
                if (
                    name == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "subject"
                ):
                    getattrs[key] = getattrs.get(key, 0) + 1
                if name in PERSON_HELPERS:
                    people[key] = people.get(key, 0) + 1
            for child in ast.iter_child_nodes(node):
                visit(child, where)

        visit(ast.parse(text), "<module>")
    return straight, getattrs, people


@pytest.mark.parametrize(
    ("source", "seen"),
    [
        ("auth.subject", True),
        ('str(auth.subject or "")', True),
        ("person or auth.subject", True),
        ("str(current_auth().subject)", True),
        ('str(person or "")', False),
        ("subject_in(auth, org)", False),
    ],
)
def test_the_census_sees_a_tokens_subject_however_it_is_wrapped(source: str, seen: bool) -> None:
    assert _token_subject(ast.parse(source, mode="eval").body) is seen


def test_no_grant_read_or_actor_takes_a_tokens_subject_straight() -> None:
    """Fails on `grant_map(org, auth.subject)` and its kin, and `actor_for(auth.subject,
    ...)` outside principals.py: pass `subject_in(auth, org)`, or write the actor with
    `actor_in(auth, org)`, so an operator in another org is never read as, or written
    as, a member who shares its handle."""
    straight, _, _ = _census()
    assert not straight, f"a token's subject passed straight: {straight}"


def test_every_getattr_of_a_tokens_subject_is_listed() -> None:
    """Fails on an unlisted `getattr(<x>, "subject")`, the spelling that hides a token's
    subject from the check above, and on a listed site that is gone or changed count."""
    _, found, _ = _census()
    _assert_listed(found, SUBJECT_GETATTRS)


def test_every_call_of_a_person_helper_is_listed() -> None:
    """Fails on an unlisted call of a person helper (`PERSON_HELPERS`), and on a listed site
    that is gone or changed count: each is read for what its person is for in the org it is
    passed, an operator's `platform:` spelling included. A new read in an org of a helper
    that takes no org is spelled there (`reader_in`, `in_org`), or says here why it need
    not."""
    _, _, found = _census()
    _assert_listed(found, PERSON_CALLS)


def _assert_listed(found: dict[str, int], listing: dict[str, tuple[int, str]]) -> None:
    listed = {k: n for k, (n, _why) in listing.items()}
    assert found == listed, (
        f"unlisted or changed: { {k: n for k, n in found.items() if listed.get(k) != n} }; "
        f"gone: {sorted(set(listed) - set(found))}"
    )
