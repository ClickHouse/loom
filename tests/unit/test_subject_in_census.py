"""In an org other than its own a platform admin is `platform:<subject>`
(`principals.subject_in`, `actor_in`; docs/architecture/security.md, operators and
tenant content): its grants and aliases are read under that subject, and the rows it writes
name it as their actor, so a member of the org who shares the operator's handle lends it
no grant and never reads as the operator, nor the operator as the member.

The census fails on a grant or alias read passed a token's `.subject` straight, on an
`actor_for` call fed one outside `server/core/principals.py`, on a read of a token's
`.subject`, or a `getattr(<token>, "subject")`, not listed below with why it is no grant
read and no row's subject in an org it may not be the token's own, on a call of a
person helper (`person_behind`, `token_person`, `reader_subject`, `signed_in_subject`,
`live_accounts_subject`) not listed below with what its person is for, and on
`context.caller_in` written out by hand."""

from __future__ import annotations

import ast
import contextvars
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
    (`task.list` posted by me, `task.get`, `task.cancel`), or the key of a duplicate
    check's remembered answers, is the member who shares the operator's handle, or when the
    body's `subject` or `from_subject` outranks the token, so a caller acts as someone
    else. With no token the self-service op takes the dev-mode `subject` and the task op
    its fallback."""
    from server.identity.app.namespace import resolve_subject
    from server.tasks.app import common
    from server.tracker.app import dupcheck

    with acting_as(OPERATOR):
        for spelled_in in (
            resolve_subject,
            common._caller_subject,
            common._poster_cursor_subject,
        ):
            assert spelled_in(ORG) == "platform:kim@example.com", spelled_in
            assert spelled_in(OPS) == "kim@example.com", spelled_in
        for org, named in ((ORG, AWAY), (OPS, "kim@example.com")):
            assert resolve_subject(org, "victim") == named
            assert common._caller_subject(org, "victim") == named
        assert dupcheck._recent_scope(ORG, "code-a")[1] == "platform:kim@example.com"
    assert resolve_subject(ORG, "dev") == "dev"
    assert common._caller_subject(ORG, "poster") == "poster"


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
    private notes (`asking_person`, `_asker`), or when its team writes are cut against them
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
        assert private_notes.asking_person(ORG) == ""
        assert await private_notes._asker(ORG, "team") is None
        assert private_echo.session_person(ORG) == ""
        assert private_echo.session_person(OPS) == "kim@example.com"


def test_the_rows_an_operator_writes_or_owns_in_another_org_name_it() -> None:
    """Fails when the subject a row in another org names as its writer, maker or owner (an
    edge's author, an ontology term's or a policy change's actor, a copy rule's owner, an
    invitation's maker, a forget request's actor, a link audit's labeller, a setting's or
    alias's changer, an adopting admin), the subject whose erasure fences a schema write,
    or the person whose taken-up namespaces narrow a fan-out, is the member who shares
    the operator's handle. At home it is the operator's subject."""
    from server.auth import context, single_user
    from server.identity.app import invites, namespace_membership, org_admin
    from server.insights.app.admin_routes import _admin_actor
    from server.knowledge.app import link_audits, schema_checks
    from server.memory.app import copy_rules, pipeline

    with acting_as(OPERATOR):
        for spelled_in in (
            context.caller_in,
            single_user.acting_subject,
            copy_rules._rule_person,
            invites.mail_maker,
            pipeline._forget_actor,
            namespace_membership._taker,
            lambda org: link_audits._labeller(org)["user_id"],
            org_admin.caller,
            lambda org: _admin_actor(OPERATOR, org),
            lambda org: "".join(schema_checks._callers(org)),
        ):
            assert spelled_in(ORG) == AWAY, spelled_in
            assert spelled_in(OPS) == "kim@example.com", spelled_in


def test_a_cursor_bound_to_its_caller_names_the_operator_in_another_org() -> None:
    """Fails when the caller a links cursor, an audit page's cursor, a `memory.list`
    mirror cursor or an entity suggestions cursor is bound to in another org is the member
    who shares the operator's handle, so each reads back the other's cursor. At home it is
    the operator's subject."""
    from server.insights.app import audit_pages
    from server.knowledge.app import item_links_read
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import entity_suggestions, query

    def mirror_caller(org: str) -> str:
        return query._mirror_scope(MemoryListInput(org=org, namespace="team", agent="*"))[1]

    with acting_as(OPERATOR):
        for bound_to in (
            lambda org: item_links_read._cursor_scope(org, "team")[-1],
            lambda org: audit_pages.scope("audit.list", org, {})[1],
            mirror_caller,
            lambda org: entity_suggestions._cursor_scope(org)[-1],
        ):
            assert bound_to(ORG) == AWAY, bound_to
            assert bound_to(OPS) == "kim@example.com", bound_to


def test_an_operators_skill_draft_names_it_so_it_reviews_none_of_its_own() -> None:
    """A skill draft an operator saves in another org lists it as `platform:<subject>`, the
    spelling a reviewer is read as there (`reviewers.personal_subjects`), so it is never
    an independent reviewer of its own draft."""
    from server.identity.api.models_skills import SkillFile
    from server.identity.app import skill_save
    from server.identity.domain.skill_format import SKILL_FILE, PackageReport

    state = SimpleNamespace(revisions={}, latest_revision=0, next_seq=1, next_revision=1)
    row = skill_save._row(
        ORG,
        "team",
        [SkillFile(path=SKILL_FILE, text="---\nname: s\n---\n")],
        PackageReport(name="s"),
        [],
        state,  # type: ignore[arg-type]
        {},
        OPERATOR,
        note="",
        origin={},
    )
    assert row["contributors"] == [AWAY]


def test_an_operators_rate_limit_actor_is_spelled_in_the_org_it_acts_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an operator's draws in acme are not `platform:<subject>` (a `*` token's
    would key acme's service account of the same name) or the upload route draws another
    bucket than the op gate for the same caller. In its own org the operator draws under its
    own subject, a member draws its own, and a delegation token draws its bot's at both."""
    from server.core import ratelimit
    from server.knowledge.app import upload_routes
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    drawn: list[tuple[str | None, str | None]] = []

    class Recorder:
        def check(
            self, *_a: Any, org: str | None = None, actor: str | None = None, **_k: Any
        ) -> None:
            drawn.append((org, actor))

    def target(org: str) -> gates.Target:
        return gates.Target(
            org=org, namespace="team", named_namespace="team", register_namespace="team"
        )

    callers = (
        (_token(Role.PLATFORM_ADMIN, org="*", service_account=True, subject="sa:ops"), ORG),
        (OPERATOR, ORG),
        (OPERATOR, OPS),
        (_token(Role.WRITER, org=ORG), ORG),
        (_token(Role.WRITER, org=ORG, act="sa:bot"), ORG),
    )
    monkeypatch.setattr(ratelimit, "get_limiter", Recorder)
    for auth, org in callers:
        gates.rate_limit(OPERATIONS_BY_NAME["memory.set"], auth, target(org), "")
    assert drawn == [
        (ORG, "platform:sa:ops"),
        (OPS, AWAY),
        (OPS, "kim@example.com"),
        (ORG, "kim@example.com"),
        (ORG, "sa:bot"),
    ]
    at_gate = drawn.copy()
    drawn.clear()
    monkeypatch.setattr(
        ratelimit, "admit_route", lambda *_a, org, actor, **_k: drawn.append((org, actor))
    )
    for auth, org in callers:
        upload_routes._admit(auth, org, "team")
    assert drawn == at_gate


def test_an_operators_report_cursor_reads_back_for_it_alone() -> None:
    """Fails when the cursor of acme's vector search report issued to an operator reads
    back for acme's org admin who shares its handle, or the admin's for the operator."""
    from server.core.errors import ValidationError
    from server.knowledge.api.models_vector_search import (
        VectorSearchReportEntry,
        VectorSearchReportInput,
    )
    from server.knowledge.app import vector_search_report

    def entry(namespace: str, share: float) -> VectorSearchReportEntry:
        return VectorSearchReportEntry(
            org=ORG,
            namespace=namespace,
            vector_class="memory",
            scope="shared",
            scope_kind="memory",
            configured="exact",
            serving="exact",
            threshold_state="over",
            not_helping=False,
            share=share,
            binding="vector_rows",
            scan_cpu_share=share,
            scope_vectors=1,
            projected_p95_ms=1.0,
            cpu_ms_per_search=1.0,
            rate_source="default",
            evaluated_at="2026-01-01T00:00:00Z",
        )

    listed = [entry("first", 0.9), entry("second", 0.5)]
    summary = {"report_share": 0.1}

    def page(caller: AuthInfo, cursor: str | None = None) -> Any:
        sent = VectorSearchReportInput(org=ORG, page_size=1, cursor=cursor)
        return vector_search_report.paged(sent, listed, summary, caller)

    admin = _token(Role.ADMIN, org=ORG)
    for issued_to, other in ((OPERATOR, admin), (admin, OPERATOR)):
        cursor = page(issued_to).next_cursor
        assert [e.namespace for e in page(issued_to, cursor).entries] == ["second"]
        with pytest.raises(ValidationError):
            page(other, cursor)


async def test_an_operator_reads_with_no_grant_of_a_namesake_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an operator in another org reads unmasked the field classes a member who
    shares its handle was granted, or passes as that member the own admin grant a
    restricted branch's trunk readers asks for: each is read under its `platform:`
    spelling there."""
    from server.auth import authz, field_access
    from server.code.app import repo_admin
    from server.code.app.index import maintainers

    asked: list[tuple[str, str]] = []

    async def plain(org: str, _namespace: str, subject: str) -> frozenset[str]:
        asked.append(("classes", subject))
        return frozenset()

    async def holds_own_admin(_client: Any, _org: str, _namespace: str, subject: str) -> bool:
        asked.append(("admin", subject))
        return False

    async def no_refusal(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(field_access, "_plain", plain)
    monkeypatch.setattr(maintainers, "holds_own_admin", holds_own_admin)
    monkeypatch.setattr(authz, "restricted_refusal", no_refusal)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    await field_access._listed(OPERATOR, ORG, "team")
    assert await repo_admin._inheritance_widening_refusal(OPERATOR, ORG, "repo") is not None
    assert asked == [("classes", AWAY), ("admin", AWAY)]


async def test_an_operator_is_in_no_audience_of_a_namesake_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer kept for the audience `user:kim@example.com` of another org admits the
    member, never the operator who shares the handle."""
    from server.assistant.app import feedback

    async def principals(*_a: Any) -> list[str]:
        return []

    monkeypatch.setattr(sharing, "principals", principals)
    record = SimpleNamespace(audience="user:kim@example.com", org=ORG)
    labeler = await feedback.labeler_of(OPERATOR, ORG)
    assert await feedback._in_audience(record, OPERATOR, labeler) is False  # type: ignore[arg-type]


async def test_an_operator_owns_no_setup_or_assignment_of_a_namesake_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In another org an operator completes no registration a namesake member's first write
    left open, is shown no source assignment that member made, and its worklist names it;
    a service-account operator owns no namespace of that member either."""
    from server.auth import own_namespace
    from server.identity.app import namespace, namespace_worklist
    from server.knowledge.app import sources
    from server.settings import settings

    callers: list[str] = []

    async def owner_completes(_row: Any, _org: str, _ns: str, caller: str) -> bool:
        callers.append(caller)
        return caller == "kim@example.com"

    class Gate:
        def __init__(self, *_a: Any) -> None:
            pass

        async def admits(self, *_a: Any) -> bool:
            return False

    monkeypatch.setattr(namespace, "owner_completes", owner_completes)
    monkeypatch.setattr("server.auth.authz.CachedGate", Gate)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(own_namespace, "read_sa_creator", lambda *_a: pytest.fail("read"))
    src = SimpleNamespace(org=ORG, registrant_subject="kim@example.com")
    with acting_as(OPERATOR):
        assert not await namespace._caller_completes(ORG, "team", {})
        assert (await namespace_worklist.caller_on(ORG, "team")).subject == AWAY
        assert sources._own_assignment(src, SimpleNamespace()) is None  # type: ignore[arg-type]
    assert callers == [AWAY]
    agent = _token(Role.PLATFORM_ADMIN, service_account=True)
    named = "kim@example.com"  # a namespace named after its owner
    assert not await own_namespace.creator_owns(ORG, named, named, agent)
    assert await own_namespace.creator_owns(OPS, named, named, agent)


def test_an_operators_runs_and_model_calls_name_it_in_another_org() -> None:
    """In another org the writer rule reads an operator as `platform:<subject>`, so its runs
    are no family of the member who shares its handle. Either transport publishes a call
    that names no user as the operator there, so its model calls are attributed to it, its
    read receipts file no user, and they tell its reads from another caller's
    (`_principal_recorded`). At home it is its subject."""
    from server.llm import customer
    from server.memory.app import read_receipts, run_reads
    from server.memory.domain import labels
    from server.observability import otel
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http
    from server.transport.mcp_outcome import _span_identity

    op = OPERATIONS_BY_NAME["knowledge.get"]  # its input names no user

    def over_http(org: str) -> None:
        tenant = {"org": org, "namespace": "n"}
        http._stamp_admitted_tenant(op, http._HttpCall("r", auth=OPERATOR, identity=tenant))

    def over_mcp(org: str) -> None:
        input = op.input_model(org=org, namespace="n", source_uri="doc://a")
        otel.set_loom_attributes(**_span_identity(op, input, OPERATOR, "r", "c", {}, org=org))

    def published(stamp: Any, org: str) -> tuple[Any, ...]:
        stamp(org)
        who = customer.attribution()
        reader = read_receipts.receipt_reader(
            op.input_model(org=org, namespace="n", source_uri="doc://a")
        )
        recorded = read_receipts._principal_recorded(OPERATOR)
        return who.subject, who.user_id, reader.actor, reader.user_id, recorded

    with acting_as(OPERATOR):
        for org, subject in ((ORG, AWAY), (OPS, "kim@example.com")):
            with reach.bound(reach.for_token(OPERATOR, org)):
                principal = labels.principal_of(run_reads.claims_of(OPERATOR))
                assert principal is not None and principal.family == subject
                for stamp in (over_http, over_mcp):
                    seen = contextvars.copy_context().run(published, stamp, org)
                    assert seen == (subject, subject, subject, "", True), stamp


# ---- the census -------------------------------------------------------------------------------

# The reads of a subject's grants, aliases and spellings in an org.
GRANT_READS = frozenset(
    {
        "_cached_grants",
        "_held_by",
        "_holds_admin",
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
        "holds_own_admin",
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
        "verified_handles",
        "verified_owner",
        "verified_spellings",
        "verified_tie",
        "verified_ties",
    }
)
# The names a token goes by where a census site reads its subject (`owner` is also a replay
# row's `Scope`, whose reads are listed as such).
TOKEN_NAMES = frozenset(
    {
        "a",
        "acting",
        "auth",
        "bearer",
        "caller",
        "claims",
        "info",
        "owner",
        "parent",
        "person",
        "principal",
        "token",
    }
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
    "server/transport/mcp_runs.py::subject_of": (1, "the key of the caller's MCP session"),
}
# Why a site may read a token's subject as it stands, shared by many sites below.
WHETHER = "only whether the token names a subject"
REFUSAL = "names the token's own subject in a refusal"
END_USER = (
    "only whether it is an end user's `user:` subject, which an issuer signs with viewer alone"
)
CREDENTIAL = "the token's own credential (its bot, its chain), named in no org"
REPLAY_ROW = "a replay row's `Scope` (`owner`), not a token: the subject its key was made for"
# Each read of a token's `.subject` under server/ (`_token_attribute`), by file and enclosing
# function, with how many it holds and why it needs no spelling in an org (`subject_in`):
# what it reads in the token's own org alone, a key, a refusal's words, or no token at all.
SUBJECT_READS: dict[str, tuple[int, str]] = {
    "server/assistant/app/feedback.py::_person_of": (
        3,
        "an answer's labeler, after `labeler_of` answered an operator with its spelling",
    ),
    "server/assistant/app/routes.py::_write": (
        1,
        "the ledger's subject column: the token's credential, beside `impersonated_by`",
    ),
    "server/assistant/app/runtime.py::answer_token": (
        2,
        "the subject an answer's token is minted for: the single user's, or one `delegate` mints "
        "in the token's own org alone (`claims_org`)",
    ),
    "server/assistant/app/turn_keys.py::claim": (
        1,
        "a turn key's part, hashed in the token's own org (`auth.org`)",
    ),
    "server/auth/agents.py::bot_of": (1, CREDENTIAL),
    "server/auth/agents.py::root_bot": (3, CREDENTIAL),
    "server/auth/agents.py::bot_is_bearer": (1, CREDENTIAL),
    "server/auth/agents.py::owns": (
        1,
        "an agent's own home, in its own org alone (`auth.org != org` answers False)",
    ),
    "server/auth/alias_proof.py::person_of": (
        1,
        "a person's own sign-in session, whose aliases its callers read in its own org alone",
    ),
    "server/auth/authz.py::check_acted_for": (
        2,
        "a call acting for its subject (`impersonated_by`), which wields no platform grant "
        "(`principal_own`)",
    ),
    "server/auth/authz.py::_check_token": (1, REFUSAL),
    "server/auth/authz.py::_denied_message": (1, REFUSAL),
    "server/auth/authz.py::_claims_refusal": (
        2,
        "names the token's own subject in a refusal, and asks whether it is an end user",
    ),
    "server/auth/authz.py::_creator_join_admits_member": (
        1,
        "only whether the token's subject is its own creator",
    ),
    "server/auth/authz.py::_standard_code_read": (1, END_USER),
    "server/auth/authz.py::_not_org_admin_of": (1, REFUSAL),
    "server/auth/consent.py::verify": (
        2,
        "a delegation token's person, read in the token's own org (`auth.org`)",
    ),
    "server/auth/context.py::caller_in": (1, WHETHER),
    "server/auth/context.py::caller_org": (1, WHETHER),
    "server/auth/context.py::quota_key_for": (
        1,
        "the ClickHouse quota key, `<org>:<subject>` of the token's own org",
    ),
    "server/auth/context.py::principal_of": (
        1,
        "a principal-set digest, keyed by the token's own org",
    ),
    "server/auth/context.py::resolve_my_namespaces": (1, WHETHER),
    "server/auth/delegation.py::_refuse_a_revoked_parent": (
        2,
        "the parent token's own revocation chain",
    ),
    "server/auth/delegation.py::delegate": (
        2,
        "a child's creator and parent chain; a child lives in its parent's own org alone "
        "(`_child_org`)",
    ),
    "server/auth/field_access.py::_through": (
        1,
        "leaves the token's own subject out of the other parties",
    ),
    "server/auth/gateway.py::is_end_user": (1, END_USER),
    "server/auth/gateway.py::effective_auth": (
        3,
        "a trusted caller's own subject, which then acts for another (`impersonated_by`)",
    ),
    "server/auth/gateway.py::personal_namespace": (
        1,
        "an end user's own collection: a `user:` subject, which an issuer signs with viewer alone",
    ),
    "server/auth/jwt.py::refusal_now": (2, "the token's own claims, judged again"),
    "server/auth/namespace_labels.py::declassifies": (
        1,
        "read in the token's own org (`auth.org`)",
    ),
    "server/auth/namespace_labels.py::_person_context": (
        1,
        "the subject a strict acting-for call reads as; an operator acts for nobody "
        "(`principal_own`)",
    ),
    "server/auth/namespace_labels.py::publication_requests": (
        1,
        "read in the token's own org (`auth.org`)",
    ),
    "server/auth/oauth.py::_log_out_access_token": (1, "a sign-in's own logout: its revocation"),
    "server/auth/oauth.py::_audit_logout": (
        1,
        "a sign-in's own logout, audited in its own org (`info.org`)",
    ),
    "server/auth/own_namespace.py::person_behind": (
        1,
        "spelled in the org by `in_org` before it is answered",
    ),
    "server/auth/own_namespace.py::caller_owns": (
        2,
        "only whether a subject, and an agent account's creator read after an operator was refused",
    ),
    "server/auth/own_namespace.py::creator_owns": (1, WHETHER),
    "server/auth/reach.py::person_of": (
        2,
        "spelled in the org by `in_org` (`for_token`); bare only where no reach is bound, in the "
        "token's own org (`read_receipts._person`)",
    ),
    "server/auth/reader_identity.py::reader_subject": (
        1,
        "the person `reader_subject` gives, whose own calls `PERSON_CALLS` lists",
    ),
    "server/auth/reader_identity.py::bot_name": (
        3,
        "the token's own bot name; a bot's row answers for its one org (`bot_flags.for_subject`)",
    ),
    "server/auth/reader_identity.py::bot_reader": (
        1,
        "a bot's own subject, with the labels its row declares in the org it belongs to",
    ),
    "server/auth/routes.py::whoami": (
        5,
        "the caller's own token and the subject it acts for (`acting`), answered to it",
    ),
    "server/auth/routes.py::_acting_for": (
        1,
        "the grant of the subject a trusted caller acts for, read in that subject's own org "
        "(`acting.org`)",
    ),
    "server/auth/routes.py::_consent_expiry": (
        1,
        "a delegation's renewal link, in the token's own org (`info.org`)",
    ),
    "server/auth/scim.py::refuses_auth": (
        1,
        "the token's names in its own org, which `refuses_subject` reads with `home=auth.org`",
    ),
    "server/auth/sharing.py::owns_personal": (1, END_USER),
    "server/auth/sharing.py::readable": (
        3,
        "an end user's own collection, and a log line; a `user:` subject an issuer signs with "
        "viewer alone",
    ),
    "server/auth/sharing.py::_words": (1, REFUSAL),
    "server/auth/sharing.py::missing": (1, REFUSAL),
    "server/auth/source_registration.py::_revocations": (3, "the token's own revocation keys"),
    "server/auth/unmapped_person.py::acting_as_itself": (
        1,
        "only whether the token is a trusted caller's own",
    ),
    "server/auth/working.py::_own_bot": (1, CREDENTIAL),
    "server/cli/instance_plan.py::_plan_subjects": (
        1,
        "an account's decision in an instance plan, no token",
    ),
    "server/clients/google_workspace.py::directory_identity": (
        1,
        "a Google delegated token's directory user, no Loom token",
    ),
    "server/code/app/call_identity.py::own_principals": (
        2,
        "only whether a subject, and its spellings after an operator was answered alone",
    ),
    "server/code/app/member_writes.py::is_member": (1, WHETHER),
    "server/code/app/repos.py::_spellings": (
        1,
        "only whether the subject asked is the token's own, which `spelled_in` spells in each org",
    ),
    "server/code/app/search_cursor.py::params_hash": (
        1,
        "a cursor hash's part, beside the token id",
    ),
    "server/code/app/source.py::readable_code": (
        1,
        "a cache key's part, beside the org and the token id",
    ),
    "server/core/idempotency.py::check_owned": (1, REPLAY_ROW),
    "server/core/idempotency.py::record_marker": (2, REPLAY_ROW),
    "server/core/principals.py::subject_in": (2, "the spelling itself"),
    "server/erasure/app/handlers.py::handle_erasure_request": (1, REFUSAL),
    "server/identity/app/admin_account_routes.py::_by": (
        1,
        "`admin:<subject>`, the platform admin API's own spelling, which names no member",
    ),
    "server/identity/app/admin_account_routes.py::_only_a_person": (
        1,
        "only whether the token is a service account's",
    ),
    "server/identity/app/agent_shares.py::_parties": (
        2,
        "an agent's own, in its own org alone (`auth.org != org` refuses)",
    ),
    "server/identity/app/caller_home.py::_gate_view": (
        1,
        "a fallback home the gate then asks without platform reach (`admits_without_reach`)",
    ),
    "server/identity/app/caller_home.py::_provisioned": (
        4,
        "in the token's own org alone (`auth.org != org` answers '')",
    ),
    "server/identity/app/delegation.py::handle_grant": (
        1,
        "a person's consent, in the token's own org (`auth.org`)",
    ),
    "server/identity/app/grants.py::handle_grants_pending_for_me": (1, WHETHER),
    "server/identity/app/invites.py::mail_maker": (1, "spelled in the org by `in_org`"),
    "server/identity/app/invites.py::_accepter": (
        2,
        "a person accepting, in its own org alone (`auth.org != org` refuses)",
    ),
    "server/identity/app/me_callers.py::require_authed_caller": (
        1,
        "the token's subject beside its own org (`info.org`)",
    ),
    "server/identity/app/me_callers.py::remember_caller": (
        1,
        "the ledger's caller: the token's subject beside the org it acted in",
    ),
    "server/identity/app/me_callers.py::_verified_caller": (
        1,
        "the token's subject beside its own org (`info.org`)",
    ),
    "server/identity/app/me_service_accounts.py::dev_caller": (
        1,
        "the token's subject beside its own org (`info.org`)",
    ),
    "server/identity/app/me_service_accounts.py::_check_capture_credential": (
        1,
        "the parent token's admin, read in its own org (`parent.org`)",
    ),
    "server/identity/app/me_service_accounts.py::_create_token": (
        1,
        "the parent token's subject beside its own org (`parent.org`)",
    ),
    "server/identity/app/members_in.py::_draw": (1, "the rate-limit key of the bearer"),
    "server/identity/app/members_in.py::_registered": (
        3,
        "a bot's own row, in its own org (`_own_org`)",
    ),
    "server/identity/app/namespace.py::admit_restrict": (1, WHETHER),
    "server/identity/app/namespace.py::admit_person_rule": (1, WHETHER),
    "server/identity/app/namespace.py::owner_reads": (
        2,
        "in the token's own org alone (`auth.org != org` answers False)",
    ),
    "server/identity/app/namespace.py::handle_namespace_browse": (
        2,
        "a delegated token's own standing (its creator set), which wields no platform grant "
        "(`principal_own`)",
    ),
    "server/identity/app/namespace_autoregister.py::row_owner": (
        2,
        "a new namespace's owner, only for a token of the org (`claims_org`)",
    ),
    "server/identity/app/namespace_snapshot.py::handle_namespace_snapshot": (
        1,
        "an audit tail row's `subject` column (`namespace_tail`), no token",
    ),
    "server/identity/app/orgs.py::_mail_receipt": (
        1,
        "the caller's own login email, read in the token's own org",
    ),
    "server/identity/app/registration.py::admin_grantee": (
        1,
        "a delegated token's own subject (its creator set), which wields no platform grant "
        "(`principal_own`)",
    ),
    "server/identity/app/reviewers.py::person": (1, WHETHER),
    "server/identity/app/reviewers.py::reviewer_subjects": (1, WHETHER),
    "server/identity/app/scim_groups.py::_caller": (
        1,
        "an org's own SCIM token, in its own org (`auth.org`)",
    ),
    "server/insights/app/admin_routes.py::_admin_actor": (
        1,
        "the actor of a row of no org (`-`, a settings change); a row of one org is spelled",
    ),
    "server/insights/app/admin_routes.py::admin_token_mint": (
        2,
        "the creator of a token `delegate` mints in the caller's own org alone (`claims_org`); "
        "with auth off the dev bearer's own",
    ),
    "server/insights/app/admin_routes.py::_audit_mint": (
        1,
        "a mint's audit row, after `delegate` minted in the caller's own org alone",
    ),
    "server/insights/app/admin_routes.py::admin_request_alerts": (
        1,
        "only whether a subject, in the token's own org alone (`info.org != input.org` refuses)",
    ),
    "server/insights/app/cell_admin_actions.py::settings_set": (
        1,
        "a cell admin bot's own subject, on a deployment-wide setting",
    ),
    "server/insights/app/cell_admin_auth.py::_principal": (
        2,
        "only whether the token is a cell admin bot's own (`sa:`)",
    ),
    "server/insights/app/cell_admin_auth.py::verify_registered_bot": (
        2,
        "a cell admin bot's own name and revocation keys",
    ),
    "server/insights/app/cell_admin_routes.py::_perform": (
        2,
        "a cell admin bot's own subject, on the cell's own audit rows",
    ),
    "server/insights/app/cell_admin_security_actions.py::_subject": (
        1,
        "a cell admin bot's own subject, on the cell's own rows",
    ),
    "server/insights/domain/security_canary.py::is_canary": (
        1,
        "only whether the token is the canary principal of the canary org",
    ),
    "server/knowledge/app/access_explain.py::_admitted": (
        1,
        "the person an explanation is about (`_Person`), no token",
    ),
    "server/knowledge/app/access_explain.py::_granted": (
        1,
        "the person an explanation is about (`_Person`), no token",
    ),
    "server/knowledge/app/connected_accounts.py::_subject_in_standing": (
        1,
        "a session's standing key, in the token's own org (`auth.org`)",
    ),
    "server/knowledge/app/mcp_worker_setup_register.py::_replace": (
        1,
        "a setup's caller, the owner of the approved account it read (`SetupAuthority.state`), no "
        "token",
    ),
    "server/knowledge/app/mcp_worker_setup_register.py::_write": (
        1,
        "a setup's caller, the owner of the approved account it read (`SetupAuthority.state`), no "
        "token",
    ),
    "server/knowledge/app/mcp_worker_setup_source.py::caller_agent": (
        1,
        "the key a preview is bound to: the calling agent, else the token's own subject",
    ),
    "server/knowledge/app/people.py::token_person": (1, END_USER),
    "server/knowledge/app/source_worker_turns.py::_worker_subject": (
        1,
        "a source worker's own, in its own org alone (`auth.org != org` answers '')",
    ),
    "server/knowledge/domain/mcp_worker_setup.py::_require_authority": (
        3,
        "a setup's caller (`SetupCaller`), the owner of the approved account it read, no token",
    ),
    "server/knowledge/domain/mcp_worker_setup.py::plan_worker_setup": (
        1,
        "a setup's caller (`SetupCaller`), the owner of the approved account it read, no token",
    ),
    "server/live/app/broker.py::request_reach": (
        2,
        "a live reach, which serves the token's own org alone (`org=auth.org`)",
    ),
    "server/llm/identity.py::split_by": (
        1,
        "an `Attribution`'s subject, spelled in its org where it was made (`customer.attribution`)",
    ),
    "server/llm/identity.py::_values": (
        1,
        "an `Attribution`'s subject, spelled in its org where it was made (`customer.attribution`)",
    ),
    "server/memory/app/blacklist.py::_require_scope_authority": (1, REFUSAL),
    "server/memory/app/capture_review.py::credential": (
        1,
        "a cache key's part, beside the token id",
    ),
    "server/memory/app/copy_rules.py::handle_copy_rule_run": (1, WHETHER),
    "server/memory/app/lock.py::_actor": (1, WHETHER),
    "server/memory/app/provenance.py::writer_actor": (1, WHETHER),
    "server/memory/app/read_receipts.py::_principal_recorded": (
        1,
        "only whether the token's creator is its own subject",
    ),
    "server/memory/app/run_reads.py::claims_of": (1, WHETHER),
    "server/memory/app/search/trace.py::reader_actors": (1, WHETHER),
    "server/memory/app/verify.py::_actor_for_caller": (1, WHETHER),
    "server/memory/domain/labels.py::principal_of": (
        3,
        "the writer rule's `Claims`, spelled in the org by `run_reads.claims_of`",
    ),
    "server/observability/invocation.py::mark_batch_request": (
        2,
        "a trace span's user, beside the token's own org",
    ),
    "server/observability/otel.py::stamp_token_identity": (
        1,
        "a trace span's user, beside the token's own org",
    ),
    "server/tasks/app/per_item.py::identities": (1, WHETHER),
    "server/transport/_common.py::op_audit_actor": (1, "the actor of a row of no org (`-`)"),
    "server/transport/access_refusal.py::refusal": (1, REFUSAL),
    "server/transport/gates.py::authorize": (
        1,
        "a personal namespace provisioned in the token's own org (`auth.org`)",
    ),
    "server/transport/gates.py::_trust_group": (1, CREDENTIAL),
    "server/transport/gates.py::idempotency_check": (
        1,
        "an idempotency key's part, hashed in the token's own org (`keyed_org`); the row "
        "names the caller as `subject_in` gives it in `filed_under`",
    ),
    "server/transport/mcp.py::recall": (1, "a cache key's part, beside the token's own org and id"),
    "server/transport/mcp_runs.py::caller_session": (
        1,
        "an MCP session's caller, in the token's own org (`auth.org`)",
    ),
    "server/transport/mcp_runs.py::run_id_for": (
        1,
        "an MCP session's caller (`caller_session`), in the token's own org",
    ),
    "server/transport/mcp_runs.py::_begin": (
        1,
        "an MCP session's caller (`caller_session`), in the token's own org",
    ),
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
    "server/knowledge/app/ingest.py::_mail_options": (
        1,
        "whose own threads an `own_mail` upload writes; a token that acts for no person is refused",
    ),
    "server/knowledge/app/live_search.py::_refusal": (
        2,
        "only whether the token names a person; a live search serves the token's own org "
        "alone (`auth.org != org` refuses)",
    ),
    "server/knowledge/app/presenters.py::list_presentable": (
        1,
        "whose presenter rows mark the listed sources, read only in the token's own org "
        "(`auth.org == org`)",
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
    "server/memory/app/copy_rules.py::_project_rule_id": (
        1,
        "whose own rule sends a session's project lessons; an operator's `platform:` "
        "spelling owns no rule",
    ),
    "server/memory/app/labels.py::_person_writer": (
        1,
        "the writer whose personal collection a write's label may leave out",
    ),
    "server/memory/app/private_echo.py::session_person": (
        1,
        "whose private notes a team write is cut against, none for an operator",
    ),
    "server/memory/app/private_notes.py::asking_person": (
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
    "server/transport/mcp_primer.py::_initialize_instructions": (
        1,
        "only whether a person stands behind the token, in the token's own org",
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
    return _token_attribute(node)


def _token_attribute(node: ast.AST) -> bool:
    """`<token>.subject`, `<x>.<token>.subject` or `current_auth().subject` itself, the
    call bare or module-qualified (`context.current_auth()`)."""
    if not (isinstance(node, ast.Attribute) and node.attr == "subject"):
        return False
    owner = node.value
    if isinstance(owner, ast.Name):
        return owner.id in TOKEN_NAMES
    if isinstance(owner, ast.Attribute):
        return owner.attr in TOKEN_NAMES
    func = owner.func if isinstance(owner, ast.Call) else None
    return (isinstance(func, ast.Name) and func.id == "current_auth") or (
        isinstance(func, ast.Attribute) and func.attr == "current_auth"
    )


def _called(call: ast.Call) -> str:
    """The name a call calls: `f` of `f(...)` and of `x.f(...)`."""
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


@functools.cache
def _census() -> tuple[list[str], dict[str, int], dict[str, int], dict[str, int]]:
    """(the grant reads and `actor_for` calls fed a token's subject, as `file::function:
    line`; the `getattr(<x>, "subject")` sites, the person helper calls and the reads of a
    token's `.subject`, each counted by file and function)."""
    straight: list[str] = []
    getattrs: dict[str, int] = {}
    people: dict[str, int] = {}
    reads: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "subject" not in text and not any(h in text for h in PERSON_HELPERS):
            continue
        rel = path.relative_to(ROOT).as_posix()

        def visit(node: ast.AST, where: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                where = node.name
            if _token_attribute(node):
                key = f"{rel}::{where}"
                reads[key] = reads.get(key, 0) + 1
            if isinstance(node, ast.Call):
                name = _called(node)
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
    return straight, getattrs, people, reads


@pytest.mark.parametrize(
    ("source", "seen"),
    [
        ("auth.subject", True),
        ('str(auth.subject or "")', True),
        ("person or auth.subject", True),
        ("str(current_auth().subject)", True),
        ('str(person or "")', False),
        ("subject_in(auth, org)", False),
        ("auth_context.current_auth().subject", True),
    ],
)
def test_the_census_sees_a_tokens_subject_however_it_is_wrapped(source: str, seen: bool) -> None:
    assert _token_subject(ast.parse(source, mode="eval").body) is seen


def test_no_grant_read_or_actor_takes_a_tokens_subject_straight() -> None:
    """Fails on `grant_map(org, auth.subject)` and its kin, and `actor_for(auth.subject,
    ...)` outside principals.py: pass `subject_in(auth, org)`, or write the actor with
    `actor_in(auth, org)`, so an operator in another org is never read as, or written
    as, a member who shares its handle."""
    straight, _, _, _ = _census()
    assert not straight, f"a token's subject passed straight: {straight}"


def test_every_getattr_of_a_tokens_subject_is_listed() -> None:
    """Fails on an unlisted `getattr(<x>, "subject")`, the spelling that hides a token's
    subject from the check above, and on a listed site that is gone or changed count."""
    _, found, _, _ = _census()
    _assert_listed(found, SUBJECT_GETATTRS)


def test_every_read_of_a_tokens_subject_is_listed() -> None:
    """Fails on an unlisted read of a token's `.subject` (`_token_attribute`), and on a
    listed site that is gone or changed count. A read of who the token is in an org other
    than its own, for a grant, a match or a row's subject, takes `subject_in(auth, org)`
    (`actor_in`, `in_org`), which this census does not count; any other read says here
    why it needs no spelling."""
    _, _, _, found = _census()
    _assert_listed(found, SUBJECT_READS)


def test_every_call_of_a_person_helper_is_listed() -> None:
    """Fails on an unlisted call of a person helper (`PERSON_HELPERS`), and on a listed site
    that is gone or changed count: each is read for what its person is for in the org it is
    passed, an operator's `platform:` spelling included. A new read in an org of a helper
    that takes no org is spelled there (`reader_in`, `in_org`), or says here why it need
    not."""
    _, _, found, _ = _census()
    _assert_listed(found, PERSON_CALLS)


def _assert_listed(found: dict[str, int], listing: dict[str, tuple[int, str]]) -> None:
    listed = {k: n for k, (n, _why) in listing.items()}
    assert found == listed, (
        f"unlisted or changed: { {k: n for k, n in found.items() if listed.get(k) != n} }; "
        f"gone: {sorted(set(listed) - set(found))}"
    )


def _request_tokens(fn: ast.AST) -> set[str]:
    """The names `fn` binds the request's token to: `auth = current_auth()`, annotated or
    not, or `(auth := current_auth())`."""
    tokens: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            continue
        if isinstance(node.value, ast.Call) and _called(node.value) == "current_auth":
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            tokens.update(t.id for t in targets if isinstance(t, ast.Name))
    return tokens


def _hand_spelled_callers(tree: ast.AST, rel: str) -> list[str]:
    """`file::function:line` of each `subject_in(<token>, org)` of the request's token
    (`current_auth()`) that is `context.caller_in(org)` written out: as the branch a
    conditional expression (`x if <test> else y`) takes when the token is there, where the
    test asks only whether it is (`_branch_on`), or in a function that reads the token for
    nothing but that (`_asks_present`). The function-level path reads no polarity: a
    function that spells the subject of a missing token raises whenever none is bound and
    returns its fallback when one is, so no working site has that shape."""
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name == "caller_in":
            continue
        tokens = _request_tokens(fn)
        if not tokens:
            continue
        parent = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}
        for token in tokens:
            uses = [
                n
                for n in ast.walk(fn)
                if isinstance(n, ast.Name) and n.id == token and isinstance(n.ctx, ast.Load)
            ]
            spelled = [
                call
                for u in uses
                if isinstance(call := parent[u], ast.Call)
                and _called(call) == "subject_in"
                and call.args[0] is u
            ]
            if spelled and (
                any(_branch_on(call, token, parent) for call in spelled)
                or all(parent[u] in spelled or _asks_present(u, parent) for u in uses)
            ):
                found.append(f"{rel}::{fn.name}:{spelled[0].lineno}")
    return found


def _branch_on(call: ast.Call, token: str, parent: dict[ast.AST, ast.AST]) -> bool:
    """Whether `call` is the branch of `... if <test> else ...` taken when `token` is there,
    and `<test>` asks nothing but whether it is (`_present_when`)."""
    cond = parent[call]
    if not isinstance(cond, ast.IfExp) or call is cond.test:
        return False
    present = _present_when(cond.test, token)
    return present is not None and (call is cond.body) == present


def _present_when(test: ast.AST, token: str) -> bool | None:
    """True where `test` holds when `token` is there, False where it holds when it is not,
    None where it asks anything else. Holding when it is there: a truth test of the token
    (`_is_token`), `is not None` (`_none_test`) and an `and` of such; when it is not:
    `is None` and an `or` of such. `not` turns either around."""
    if isinstance(test, ast.BoolOp):
        want = isinstance(test.op, ast.And)
        sides = {_present_when(value, token) for value in test.values}
        return want if sides == {want} else None
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _present_when(test.operand, token)
        return None if inner is None else not inner
    if isinstance(test, ast.Compare):
        read = [side for side in (test.left, *test.comparators) if _is_token(side, token)]
        return _none_test(test, read[0]) if len(read) == 1 else None
    return True if _is_token(test, token) else None


def _is_token(node: ast.AST, token: str) -> bool:
    """Whether `node` reads `token`: its name, `(<token> := current_auth())`, or the
    `.subject` of either."""
    if isinstance(node, ast.Attribute) and node.attr == "subject":
        node = node.value
    if isinstance(node, ast.NamedExpr):
        bound = node.value
        return (
            node.target.id == token
            and isinstance(bound, ast.Call)
            and _called(bound) == "current_auth"
        )
    return isinstance(node, ast.Name) and node.id == token


def _none_test(cmp: ast.Compare, node: ast.AST) -> bool | None:
    """True for `node is not None`, False for `node is None`, with None on either side;
    None for any other comparison."""
    if len(cmp.ops) != 1 or not isinstance(cmp.ops[0], (ast.Is, ast.IsNot)):
        return None
    other = cmp.comparators[0] if cmp.left is node else cmp.left
    if not (isinstance(other, ast.Constant) and other.value is None):
        return None
    return isinstance(cmp.ops[0], ast.IsNot)


def _asks_present(use: ast.Name, parent: dict[ast.AST, ast.AST]) -> bool:
    """Whether this read of the token, or of its `.subject`, asks only whether there is one:
    compared `is None` or `is not None` with None on either side (`_none_test`), negated
    with `not`, an operand of `and` before its last (its value passes on only when it is
    falsy), or tested for truth, alone or under `and` and `or`."""
    node: ast.AST = use
    up = parent[node]
    if isinstance(up, ast.Attribute) and up.attr == "subject":
        node, up = up, parent[up]
    if isinstance(up, ast.Compare):
        return _none_test(up, node) is not None
    while isinstance(up, ast.BoolOp):
        if isinstance(up.op, ast.And) and node is not up.values[-1]:
            return True
        node, up = up, parent[up]
    if isinstance(up, ast.UnaryOp):
        return isinstance(up.op, ast.Not)
    return isinstance(up, (ast.If, ast.IfExp, ast.While, ast.Assert)) and up.test is node


@pytest.mark.parametrize(
    ("body", "by_hand"),
    [
        ('auth = current_auth()\nreturn subject_in(auth, org) if auth is not None else ""', True),
        (
            'auth = current_auth()\nx = auth.roles\nreturn "" if auth is None else subject_in(auth, org)',
            True,
        ),
        (
            "auth = current_auth()\nif auth is None:\n    return ''\nreturn subject_in(auth, org)",
            True,
        ),
        (
            'auth = context.current_auth()\nreturn auth.roles, subject_in(auth, org) if auth else ""',
            True,
        ),
        (
            'auth: AuthInfo | None = current_auth()\nreturn subject_in(auth, org) if auth else ""',
            True,
        ),
        ("if (auth := current_auth()) is None:\n    return ''\nreturn subject_in(auth, org)", True),
        ("auth = current_auth()\nreturn auth.roles, subject_in(auth, org)", False),
        (
            "auth = current_auth()\nx = auth.roles\n"
            "return subject_in(auth, org) if wants else auth.creator",
            False,
        ),
        ('return subject_in(auth, org) if auth is not None else ""', False),
        (
            "auth = current_auth()\n"
            "return subject_in(auth, org) if auth.is_service_account else person_behind(auth, org)",
            False,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            'return subject_in(auth, org) if auth is not None and wants else ""',
            False,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            'return subject_in(auth, org) if auth.subject.startswith("sa:") else ""',
            False,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            'return subject_in(auth, org) if auth.subject == "root" else "-"',
            False,
        ),
        (
            "auth = current_auth()\nreturn auth is not None and subject_in(auth, org) == wants",
            True,
        ),
        ('auth = current_auth()\nreturn auth and subject_in(auth, org) or "-"', True),
        (
            "auth = current_auth()\nx = auth.roles\n"
            'return subject_in(auth, org) if auth is not None and auth.subject else ""',
            True,
        ),
        (
            "auth = current_auth()\nif auth is None or not auth.subject:\n"
            '    return ""\nreturn subject_in(auth, org)',
            True,
        ),
        (
            'auth = current_auth()\nif auth.subject.startswith("sa:"):\n'
            '    return subject_in(auth, org)\nreturn ""',
            False,
        ),
        (
            'auth = current_auth()\nname = auth.subject or "-"\n'
            "return subject_in(auth, org) if wants else name",
            False,
        ),
        # the token bound in the test itself, and read for more after it
        (
            'name = subject_in(auth, org) if (auth := current_auth()) is not None else ""\n'
            "return name, auth.roles",
            True,
        ),
        # None on the left of the comparison
        (
            "auth = current_auth()\nif None is auth:\n    return ''\nreturn subject_in(auth, org)",
            True,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            "return '' if None is auth else subject_in(auth, org)",
            True,
        ),
        # the token's subject in the branch taken when there is no token, in a function that
        # also reads the token for more (`auth.roles`)
        (
            "auth = current_auth()\nx = auth.roles\n"
            "return subject_in(auth, org) if auth.subject is None else ''",
            False,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            "return subject_in(auth, org) if auth is None else ''",
            False,
        ),
        (
            "auth = current_auth()\nx = auth.roles\n"
            "return subject_in(auth, org) if not auth else ''",
            False,
        ),
    ],
)
def test_the_census_sees_the_request_caller_spelled_by_hand(body: str, by_hand: bool) -> None:
    lines = "".join(f"    {line}\n" for line in body.splitlines())
    tree = ast.parse(f"def f(org, wants, auth=None):\n{lines}")
    assert bool(_hand_spelled_callers(tree, "m.py")) is by_hand


def test_the_request_caller_in_an_org_is_spelled_by_caller_in_alone() -> None:
    """Fails on `context.caller_in(org)` written out by hand (`_hand_spelled_callers`), so
    how an operator is named in another org is decided in one place. A conditional
    expression (`x if <test> else y`) whose test only checks that the request's token is
    there, with `subject_in(<token>, org)` in the branch it takes when the token is there,
    is always `caller_in(org) or <fallback>`, and the caller in a function that reads the
    token only to check it is there is always `caller_in(org)`. Any other function spells
    the caller from the token it holds."""
    found = [
        site
        for path in sorted((ROOT / "server").rglob("*.py"))
        if "subject_in" in (text := path.read_text(encoding="utf-8"))
        for site in _hand_spelled_callers(ast.parse(text), path.relative_to(ROOT).as_posix())
    ]
    assert not found, f"caller_in written out: {found}"
