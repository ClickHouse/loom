"""`erasure.export` and field classes: in every scope, a page of the `knowledge` section
is refused where a field class is hidden from the request in a namespace that stores a
chunk of the page, and is served whole to a request that reads every class there. The
section reads and the grant reads are stand-ins, and so is the person of the person
case. `field_access.held` is the real one in every case but the 503 case. The gate is
the real one in the user, list, person and personal-collection cases and for the three
callers of the serving case that have no other party; `parties_world` and `_admission`
stand in for it elsewhere, except in the 503 case, whose calls have no auth."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
from server.auth import authz, field_access, reach, sharing
from server.auth.jwt import AuthInfo
from server.core import grant_cache, request_work
from server.core.errors import AuthInsufficientError
from server.core.field_classes import Declaration, OrgClasses
from server.core.key_range import key_json
from server.core.principals import personal_name, subject_in
from server.erasure.api.erasure import ErasureExportInput
from server.erasure.app import handlers as h
from server.erasure.app import person_export, speaker_added
from server.erasure.domain import export_pages
from server.erasure.domain.scopes import parse_speaker_scope
from server.knowledge.app import field_masking
from server.operations.base import Role
from tests.unit._field_class_world import classed_world, parties_world, requests_with_another_party
from tests.unit.principals import acting_as, principal

ORG = "org-a"
ONE, TWO = "doc://made-up/one", "doc://made-up/two"
VALUE = "ACME-7"
IN_A = Declaration("a", "customer", "customer_id", "facet:plans/customer")
IN_B = Declaration("b", "customer", "customer_id", "facet:plans/customer")
PREVIEW = "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
# The key a knowledge page's next page reads past (`KNOWLEDGE_KEY`).
FOLLOWING = ("a", "fake-ngram-1024", TWO, 0)
LISTED = frozenset({"customer_id"})


def _chunk(namespace: str, uri: str = ONE) -> dict[str, Any]:
    """A chunk row as the section exports it: its text and metadata hold the value."""
    return {"namespace": namespace, "source_uri": uri, "chunk_idx": 0,
            "content": f"renew the plan of {VALUE}", "context": "Plans", "tags": [],
            "doc_metadata": json.dumps({"customer": VALUE}), "chunk_metadata": "{}",
            "embedding_model": "fake-ngram-1024"}  # fmt: skip


@dataclass
class Sections:
    """What the stand-ins of an export's section reads answer, and what they saw: `chunks`
    the page of the `knowledge` section and `following` the key its next page reads past;
    `memory` the page of the `memory` section and `memory_following` its key; `read` each
    section read, in order; `audited` each audit row asked for; `grants` the role
    `authz.grant_role_for` answers."""

    chunks: list[dict[str, Any]] = field(default_factory=list)
    following: tuple[Any, ...] | None = None
    memory: list[dict[str, Any]] = field(default_factory=list)
    memory_following: tuple[Any, ...] | None = None
    read: list[str] = field(default_factory=list)
    audited: list[Any] = field(default_factory=list)
    grants: dict[tuple[str, str, str], Role] = field(default_factory=dict)


@pytest.fixture
def sections(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sections]:
    s = Sections()

    async def memory(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], Any]:
        s.read.append("memory")
        return [dict(r) for r in s.memory], s.memory_following

    async def knowledge(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], Any]:
        s.read.append("knowledge")
        return [dict(r) for r in s.chunks], s.following

    def empty(name: str) -> Any:
        async def read(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], None]:
            s.read.append(name)
            return [], None

        return read

    async def emit(*a: Any, **kw: Any) -> str:
        s.audited.append((a, kw))
        return "h"

    async def grant(org: str, ns: str, subject: str) -> Role | None:
        return s.grants.get((org, ns, subject))

    import server.code.domain.index.repos as repos

    monkeypatch.setattr(h, "_export_memory", memory)
    monkeypatch.setattr(h, "_export_knowledge", knowledge)
    for name in ("memory_records", "conversations", "threads", "agent_events", "audit_log"):
        section = "conversation_threads" if name == "threads" else name
        monkeypatch.setattr(h, f"_export_{name}", empty(section))
    monkeypatch.setattr(h, "_receipts_page", empty(export_pages.RECEIPTS))
    monkeypatch.setattr(h.audit, "emit", emit)
    monkeypatch.setattr(h.audit, "emit_many", emit)
    monkeypatch.setattr(repos, "configured_repos", list)
    monkeypatch.setattr(authz, "grant_role_for", grant)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset())
    yield s
    nc.reset()


def _declare(monkeypatch: pytest.MonkeyPatch, *declared: Declaration) -> None:
    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(declared)

    monkeypatch.setattr(field_masking, "org_classes", org_classes)


def _grant_maps(
    monkeypatch: pytest.MonkeyPatch, ranks: dict[str, int], classes: frozenset[str] = frozenset()
) -> None:
    """Every subject's grants: a live grant of each namespace of `ranks`, listing
    `classes` there, which a collection's grants list too."""

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        listed = dict.fromkeys(ranks, classes) if classes else {}
        return grant_cache.GrantMap(ranks=dict(ranks), classes=listed)

    async def granted(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        return classes

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(sharing, "granted_classes", granted)


def _viewer_of(monkeypatch: pytest.MonkeyPatch, sections: Sections, namespace: str) -> AuthInfo:
    """The org admin `ci` signed in itself, whose own grant on `namespace`, a restricted
    namespace, is a viewer grant that lists no class."""
    nc._cache[ORG] = (1e12, frozenset({namespace}))
    sections.grants[(ORG, namespace, "ci")] = Role.VIEWER
    _grant_maps(monkeypatch, {namespace: 1})
    return principal(
        "org_admin", org=ORG, namespaces=(namespace,), subject="ci", service_account=False
    )


def _agent_of_a_bot(monkeypatch: pytest.MonkeyPatch) -> AuthInfo:
    """An org admin token of the agent `sa:helper:triage`, with no namespace restricted:
    its bot `sa:helper` is a party of each request, and no grant lists a class."""

    async def none(*_a: Any) -> None:
        return None

    monkeypatch.setattr(authz, "subject_grant_role", none)
    monkeypatch.setattr(field_access, "inheriting_creator", none)
    _grant_maps(monkeypatch, {})
    return principal("org_admin", org=ORG, namespaces=("*",), subject="sa:helper:triage")


def _admission(monkeypatch: pytest.MonkeyPatch, *, admits: bool = True) -> None:
    """The admin check of a namespace's export, which `parties_world` leaves out."""

    async def check(*_a: Any, **_k: Any) -> None:
        if not admits:
            raise PermissionError("role 'admin' required on namespace 'a'")

    monkeypatch.setattr(authz, "check_authorized", check)


def _class_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each namespace whose classes are read from here on, by the real `held`."""
    read: list[str] = []
    real = field_access.held

    async def held(org: str, namespace: str) -> Any:
        read.append(namespace)
        return await real(org, namespace)

    monkeypatch.setattr(field_access, "held", held)
    return read


@contextmanager
def _as(auth: AuthInfo | None, bound: reach.Reach | None = None) -> Iterator[None]:
    """A request of `auth` past the gate, under `bound` or the reach its token binds."""
    with acting_as(auth), reach.bound(bound or reach.for_token(auth, ORG), metered=False):
        yield


def _export(scope_type: str, scope_value: str, **kw: Any) -> ErasureExportInput:
    return ErasureExportInput(
        org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ci", **kw
    )


def _refused_for(refused: AuthInsufficientError, namespace: str) -> None:
    """The refusal for the class hidden in `namespace`: the op, the namespace, the class
    and the two ways out, and no value or party of the request."""
    assert refused.status_code == 403
    assert refused.extra == {"reason": "field_class_not_granted"}
    message = refused.message
    assert "erasure.export" in message and f"'{namespace}'" in message
    assert "'customer_id'" in message
    assert speaker_added._SENT_ALONE in message and field_masking._GRANT_STEP in message
    assert not any(word in message for word in (VALUE, "helper", "group:g", "u1", "gateway"))


async def _served(sections: Sections, auth: AuthInfo | None, export: ErasureExportInput) -> None:
    """The export answers the chunks field for field, counts its sections in the answer's
    order, and names the section's next page by the key the read gave."""
    out = await h.handle_erasure_export(export)
    assert out.knowledge is not None and out.knowledge.rows == sections.chunks
    assert out.counts["knowledge"] == len(sections.chunks)
    assert list(out.counts) == list(export_pages.sections_of(export.scope_type, per_user=False))
    assert out.knowledge.next is not None
    scope = export_pages.cursor_scope(
        subject_in(auth, ORG) if auth is not None else "",
        ORG,
        export.scope_type,
        export.scope_value,
        export.requester,
        export.section_limit,
        export.include_tombstoned,
    )
    cursor = export_pages.decode(
        out.knowledge.next.arguments["cursor"],
        scope,
        now=time.time(),
        ttl_s=h.settings.search_page_ttl_s,
    )
    assert (cursor.section, cursor.after) == ("knowledge", {"k": key_json(FOLLOWING)})


async def test_a_namespace_export_refuses_a_page_of_chunks_where_a_class_is_hidden_from_the_request(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace's export answers 403 `field_class_not_granted` for a page of its
    chunks to each request a class of the namespace is hidden from: an admin under an
    audience, an agent of a bot, a person whose call runs through a bot, and a person or
    a bot on a call a trusted caller carries. The refusal names the op, the namespace,
    the class and the two ways out, and no value or party; no audit row is written."""
    parties_world(monkeypatch, [IN_A])
    _admission(monkeypatch)
    sections.chunks = [_chunk("a")]
    requests = await requests_with_another_party(
        monkeypatch, "erasure.export", org=ORG, namespace="a"
    )
    assert len(requests) == 5
    for auth, bound in requests:
        with _as(auth, bound), pytest.raises(AuthInsufficientError) as refused:
            await h.handle_erasure_export(_export("namespace", "a"))
        _refused_for(refused.value, "a")
    assert sections.audited == []


async def test_a_user_export_refuses_a_page_of_chunks_stored_where_a_class_is_hidden_from_the_request(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's export answers the 403 for a page that holds a chunk the user wrote in
    `a`, where a class is hidden from the request, beside one in `b`: to an org admin
    whose own grant on `a`, a restricted namespace, is a viewer grant that lists no
    class, and to an org admin token of an agent of a bot whose grants list none. The
    org admin is served the page once its own grant on `a` lists the class, and once
    that grant is an admin grant, which lists none."""
    _declare(monkeypatch, IN_A)
    sections.chunks = [_chunk("a"), _chunk("b", TWO)]
    viewer = _viewer_of(monkeypatch, sections, "a")
    with _as(viewer):
        assert authz.org_reach(viewer, ORG)
        assert await authz.row_reach(ORG, "a", Role.VIEWER) is True
        assert await authz.row_reach(ORG, "a", Role.ADMIN) is False
        with pytest.raises(AuthInsufficientError) as refused:
            await h.handle_erasure_export(_export("user_id", "u1"))
    _refused_for(refused.value, "a")
    assert sections.audited == []

    with _as(viewer):
        _grant_maps(monkeypatch, {"a": 1}, LISTED)
        assert not (await field_access.held(ORG, "a")).every
        out = await h.handle_erasure_export(_export("user_id", "u1"))
        assert out.knowledge is not None and out.knowledge.rows == sections.chunks
        _grant_maps(monkeypatch, {"a": 3})
        sections.grants[(ORG, "a", "ci")] = Role.ADMIN
        assert await authz.row_reach(ORG, "a", Role.ADMIN) is True
        out = await h.handle_erasure_export(_export("user_id", "u1"))
        assert out.knowledge is not None and out.knowledge.rows == sections.chunks
    sections.audited.clear()

    nc._cache[ORG] = (1e12, frozenset())
    agent = _agent_of_a_bot(monkeypatch)
    with _as(agent):
        assert authz.org_reach(agent, ORG)
        assert await authz.row_reach(ORG, "a", Role.ADMIN) is True
        assert not (await field_access.held(ORG, "a")).every
        with pytest.raises(AuthInsufficientError) as refused:
            await h.handle_erasure_export(_export("user_id", "u1"))
    _refused_for(refused.value, "a")
    assert sections.audited == []


@pytest.mark.parametrize(
    "scope_value", [json.dumps(["a", "b"]), json.dumps({"namespaces": ["a", "b"]})]
)
async def test_a_namespace_list_export_refuses_a_page_of_chunks_stored_in_a_listed_namespace_where_a_class_is_hidden(
    sections: Sections, monkeypatch: pytest.MonkeyPatch, scope_value: str
) -> None:
    """A list's export, in both forms of the list, answers the 403 for a page whose
    second chunk is stored in `b`, the one listed namespace where a class is hidden from
    the request: it names `b` and not `a`, whose chunk comes first."""
    _declare(monkeypatch, IN_B)
    sections.chunks = [_chunk("a"), _chunk("b", TWO)]
    with _as(_agent_of_a_bot(monkeypatch)), pytest.raises(AuthInsufficientError) as refused:
        await h.handle_erasure_export(_export("namespace_list", scope_value))
    _refused_for(refused.value, "b")
    assert "'a'" not in refused.value.message


async def test_the_knowledge_section_of_a_persons_export_refuses_where_a_class_is_hidden_from_the_request(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's export, whose preview's namespace declares no class, answers the 403
    for a page of the chunks its Loom user wrote where one is stored in `b` and a class
    is hidden from the request there, before a person section is read."""
    _declare(monkeypatch, IN_B)
    sections.chunks = [_chunk("b", TWO)]
    scope_value = json.dumps(
        {"preview_id": PREVIEW, "namespaces": ["a"], "identifiers": {"emails": ["u1@git.example"]}}
    )
    asked: list[str] = []

    async def person(org: str, value: str, caller: Any) -> person_export.Person:
        scope = parse_speaker_scope(value)
        return person_export.Person(org, scope, ("a",), (), "org_admin", True, {})

    async def loom_users(p: Any) -> tuple[str, ...]:
        return ("u1",)

    async def page(*_a: Any) -> tuple[list[Any], None]:
        asked.append(_a[1])
        return [], None

    monkeypatch.setattr(person_export, "person", person)
    monkeypatch.setattr(person_export, "loom_users", loom_users)
    monkeypatch.setattr(person_export, "page", page)
    with _as(_agent_of_a_bot(monkeypatch)), pytest.raises(AuthInsufficientError) as refused:
        await h.handle_erasure_export(_export("speaker", scope_value))
    _refused_for(refused.value, "b")
    assert asked == [] and sections.read == [export_pages.RECEIPTS, "knowledge"]


async def test_a_continuation_of_the_knowledge_section_refuses_and_one_of_another_section_does_not(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call with a cursor of the `knowledge` section whose page holds a chunk stored
    where a class is hidden answers the 403, and the same call is served once the grant
    lists the class. A call with a cursor of the `memory` section is served while the
    class is hidden, and reads no class."""
    parties_world(monkeypatch, [IN_A])
    _admission(monkeypatch)
    read = _class_reads(monkeypatch)
    sections.chunks, sections.following = [_chunk("a")], FOLLOWING
    sections.memory = [{"namespace": "a", "memory_key": "k", "sensitivity": ""}]
    sections.memory_following = ("a", "-", "u1", "-", "k")
    agent = principal("admin", org=ORG, namespaces=("a",), subject="sa:helper:triage")
    with _as(agent):
        # The first page is served while the grants list the class: its cursors are the
        # walk's.
        _grant_maps(monkeypatch, {"a": 1}, LISTED)
        first = await h.handle_erasure_export(_export("namespace", "a"))
        assert first.knowledge is not None and first.knowledge.next is not None
        assert first.memory is not None and first.memory.next is not None
        chunks = ErasureExportInput(**first.knowledge.next.arguments)
        memories = ErasureExportInput(**first.memory.next.arguments)

        _grant_maps(monkeypatch, {"a": 1})
        sections.read.clear()
        with pytest.raises(AuthInsufficientError) as refused:
            await h.handle_erasure_export(chunks)
        _refused_for(refused.value, "a")
        assert sections.read == ["knowledge"]
        read.clear()
        page = await h.handle_erasure_export(memories)
        assert page.memory is not None and page.memory.rows == sections.memory
        assert page.knowledge is None and read == []

        _grant_maps(monkeypatch, {"a": 1}, LISTED)
        page = await h.handle_erasure_export(chunks)
        assert page.knowledge is not None and page.knowledge.rows == sections.chunks


async def test_an_export_answers_503_where_the_classes_of_a_chunks_namespace_cannot_be_read(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An export answers 503 `field_classes_unavailable`, to be sent again after 5 s, and
    writes no audit row, for a page with a chunk stored where a role a hidden class rests
    on cannot be read, and where the declarations cannot be read. A page that holds no
    chunk reads no declaration and is served."""
    classed_world(monkeypatch, [IN_A]).unverified.add("a")
    sections.chunks = [_chunk("a")]

    async def unread(org: str) -> OrgClasses:
        raise field_masking.FieldClassesUnavailable()

    for declarations in (None, unread):
        if declarations is not None:
            monkeypatch.setattr(field_masking, "org_classes", declarations)
        with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
            await h.handle_erasure_export(_export("namespace", "a"))
        assert refused.value.status_code == 503
        assert refused.value.extra["reason"] == "field_classes_unavailable"
        assert refused.value.extra["retry_after_s"] == 5
    assert sections.audited == []
    sections.chunks = []
    out = await h.handle_erasure_export(_export("namespace", "a"))
    assert out.knowledge is not None and out.counts["knowledge"] == 0


async def test_an_export_serves_its_chunks_whole_to_a_request_that_reads_the_class(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An export serves a page of chunks stored where a field carries a class, field for
    field and with the next page's key, to each request that reads the class there: an
    org admin signed in itself, the namespace's admin alone, a call with no auth, and
    each request with another party once every grant lists the class."""
    _declare(monkeypatch, IN_A)
    _grant_maps(monkeypatch, {})
    sections.chunks, sections.following = [_chunk("a"), _chunk("a", TWO)], FOLLOWING
    org_admin = principal(
        "org_admin", org=ORG, namespaces=("*",), subject="ci", service_account=False
    )
    with _as(org_admin):
        assert await authz.row_reach(ORG, "a", Role.ADMIN) is True
        assert (await field_access.held(ORG, "a")).every
        await _served(sections, org_admin, _export("user_id", "u1"))
    alone = principal("admin", org=ORG, namespaces=("a",), subject="ci", service_account=False)
    with _as(alone):
        await _served(sections, alone, _export("namespace", "a"))
    with acting_as(None):
        await _served(sections, None, _export("namespace", "a"))

    parties_world(monkeypatch, [IN_A])
    _admission(monkeypatch)
    _grant_maps(monkeypatch, {"a": 1}, LISTED)
    for auth, bound in await requests_with_another_party(
        monkeypatch, "erasure.export", org=ORG, namespace="a"
    ):
        with _as(auth, bound):
            await _served(sections, auth, _export("namespace", "a"))


async def test_an_export_refused_for_a_class_reads_no_other_section_and_audits_no_high_row(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first page refused for a class reads the read receipts and the chunks alone:
    the `memory` section, whose page holds a high row, is not read, no audit row is
    written, and the request notes no namespace as served."""
    parties_world(monkeypatch, [IN_A])
    _admission(monkeypatch)
    sections.chunks = [_chunk("a")]
    sections.memory = [
        {"namespace": "a", "memory_key": "k", "memory_id": "id-k", "version": 1,
         "sensitivity": "high", "value": "v", "input_namespaces": [], "label_set_id": 0,
         "reach_removed": []}
    ]  # fmt: skip
    agent = principal("admin", org=ORG, namespaces=("a",), subject="sa:helper:triage")
    with _as(agent), request_work.collect_served() as served:
        with pytest.raises(AuthInsufficientError) as refused:
            await h.handle_erasure_export(_export("namespace", "a"))
    _refused_for(refused.value, "a")
    assert sections.read == [export_pages.RECEIPTS, "knowledge"]
    assert sections.audited == [] and served.namespaces == set()


async def test_an_export_of_a_user_serves_the_chunks_of_their_personal_collection(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's export serves a page whose one chunk is stored in the user's personal
    collection, which declares no class, to an org admin a class is hidden from in
    another namespace, and reads the classes of no namespace for it."""
    _declare(monkeypatch, IN_A)
    viewer = _viewer_of(monkeypatch, sections, "a")
    read = _class_reads(monkeypatch)
    mine = personal_name(ORG, "user:u1")
    sections.chunks = [_chunk(mine)]
    with _as(viewer):
        assert await authz.row_reach(ORG, mine, Role.ADMIN) is False
        out = await h.handle_erasure_export(_export("user_id", "u1"))
    assert out.knowledge is not None and out.knowledge.rows == sections.chunks
    assert read == []


async def test_a_caller_the_admission_refuses_is_told_of_no_class(
    sections: Sections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request the admin check of a namespace's export refuses gets that refusal, which
    names no class, before a chunk is read."""
    parties_world(monkeypatch, [IN_A])
    _admission(monkeypatch, admits=False)
    sections.chunks = [_chunk("a")]
    agent = principal("admin", org=ORG, namespaces=("a",), subject="sa:helper:triage")
    with _as(agent), pytest.raises(AuthInsufficientError) as refused:
        await h.handle_erasure_export(_export("namespace", "a"))
    assert refused.value.extra.get("reason") != "field_class_not_granted"
    assert "customer_id" not in refused.value.message
    assert sections.read == []
