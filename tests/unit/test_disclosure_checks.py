"""A disclosure's preview and confirm (`disclosure.decide`): the target bound before any
check, the checks in their order with the refusal each answers, the preview the server
fills from the row's items, and a confirm accepted only with the preview hash of the same
readers, items and row and every item. Also the session check, the declassify answer kept
per principal, the label a disclosure's write stores once settled, a new write's preview,
which stores nothing, a new write that merges into a stated row, and its record, which
names no item nor anything derived from one, carries the published row's label alone, and
leaves the published row in place when it is not stored."""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.auth import context, sign_in_client
from server.auth.jwt import AuthInfo
from server.core import audit_label, label_scope, request_work
from server.core.errors import (
    AudiencePersonEntryError,
    AuthInsufficientError,
    DisclosureIncompleteError,
    GovernanceOutboxUnavailable,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import sha256_value
from server.core.label_scope import ItemRef
from server.memory.api.models_labels import Disclosure, DisclosurePreview
from server.memory.app import disclosure
from server.memory.domain import labels as label_rules
from server.observability import degradations
from server.operations.base import Role

P = ItemRef("kb-docs", "https://wiki.acme.example/p")
Q = ItemRef("kb-docs", "https://wiki.acme.example/q")
IDS = sorted(disclosure.item_id(i) for i in (P, Q))


@dataclass
class World:
    ready: bool = True
    session: bool = True
    rights: bool | None = True
    writes: bool = True
    people: frozenset[str] | None = field(
        default_factory=lambda: frozenset({"a@acme.example", "b@acme.example"})
    )
    admitted: frozenset[str] = field(default_factory=lambda: frozenset({"a@acme.example"}))
    checked: int = 0
    # Whether each rights check was a decision's.
    decisions: list[bool] = field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def ready() -> bool:
        return w.ready

    async def may(org: str, items: Any, *, decision: bool = False) -> bool | None:
        w.decisions.append(decision)
        return w.rights

    async def writes(org: str, target: str) -> bool:
        return w.writes

    async def people(org: str, target: str) -> frozenset[str] | None:
        return w.people

    async def check(org: str, items: Any, people: Any) -> frozenset[str]:
        w.checked += 1
        return w.admitted

    monkeypatch.setattr(disclosure.labels, "per_item_ready", ready)
    monkeypatch.setattr(disclosure, "person_session", lambda: w.session)
    monkeypatch.setattr(disclosure, "may_disclose", may)
    monkeypatch.setattr(disclosure, "writes_target", writes)
    monkeypatch.setattr(disclosure.readers, "people_reading", people)
    monkeypatch.setattr(disclosure.item_check, "check_for_readers", check)
    return w


def _subject(**changes: Any) -> disclosure.Subject:
    base: dict[str, Any] = {
        "op": "memory.update_by_id",
        "org": "acme",
        "target": "eng",
        "items": (P, Q),
        "memory_id": "m1",
        "version": 3,
    }
    return disclosure.Subject(**{**base, **changes})


def _decide(
    subject: disclosure.Subject,
    *,
    target: str = "eng",
    items: list[str] | None = None,
    dry_run: bool = False,
    preview_sha256: str | None = None,
) -> DisclosurePreview | None:
    sent = Disclosure(target=target, disclose_items=items or [])
    return asyncio.run(
        disclosure.decide(subject, sent, dry_run=dry_run, preview_sha256=preview_sha256)
    )


def _preview(world: World) -> DisclosurePreview:
    preview = _decide(_subject(), dry_run=True)
    assert preview is not None
    return preview


# Fails when the preview names items the call chose, or counts readers wrong.
def test_the_preview_names_every_item_and_counts_the_targets_readers(world: World) -> None:
    preview = _preview(world)
    assert preview.items == IDS and preview.item_count == 2
    assert (preview.target_readers, preview.newly_reading) == (2, 1)
    assert preview.readers_over is None and len(preview.preview_sha256) == 64
    assert _decide(_subject(), items=["anything"]) == preview


# Fails when a target whose readers cannot all be named is counted, or checked.
def test_an_uncounted_target_answers_no_counts_and_runs_no_check(world: World) -> None:
    world.people = None
    preview = _preview(world)
    assert preview.target_readers is None and preview.newly_reading is None
    assert preview.readers_over == disclosure.readers.READERS_EXPAND_MAX
    assert world.checked == 0
    assert _decide(_subject(), items=IDS, preview_sha256=preview.preview_sha256) is None


# Fails when the confirm stores with the preview's hash and every item, or when either
# step checks the caller's rights with a display's plain reads.
def test_the_confirm_takes_the_previews_hash_and_every_item(world: World) -> None:
    digest = _preview(world).preview_sha256
    assert _decide(_subject(), items=IDS, preview_sha256=digest) is None
    assert world.decisions == [True, True]


# Fails when a confirm that leaves an item out is not refused with the count left out.
def test_a_confirm_that_omits_an_item_is_refused_with_its_count(world: World) -> None:
    digest = _preview(world).preview_sha256
    with pytest.raises(DisclosureIncompleteError) as refused:
        _decide(_subject(), items=IDS[:1], preview_sha256=digest)
    assert refused.value.extra["omitted"] == 1
    assert refused.value.extra["reason"] == "disclosure_incomplete"


# Fails when a confirm whose row brought an item since its preview is told it omits one:
# it names every item the preview did, and the preview moved.
def test_a_confirm_of_items_that_grew_is_told_the_preview_moved(world: World) -> None:
    digest = _preview(world).preview_sha256
    z = ItemRef("kb-docs", "https://wiki.acme.example/z")
    with pytest.raises(PreconditionFailedError) as refused:
        _decide(_subject(items=(P, Q, z)), items=IDS, preview_sha256=digest)
    assert refused.value.extra["reason"] == "preview_changed"


# Fails when a confirm is stored after the readers, the items or the row moved, or with
# an item the server did not fill.
@pytest.mark.parametrize(
    "moved",
    ["readers", "row", "extra"],
)
def test_a_moved_preview_is_refused(world: World, moved: str) -> None:
    digest = _preview(world).preview_sha256
    subject, items = _subject(), IDS
    if moved == "readers":
        world.people = frozenset({"a@acme.example"})
    elif moved == "row":
        subject = _subject(version=4)
    else:
        items = [*IDS, "knowledge:kb-docs/https://wiki.acme.example/z"]
    with pytest.raises(PreconditionFailedError) as refused:
        _decide(subject, items=items, preview_sha256=digest)
    assert refused.value.extra["reason"] == "preview_changed"


# Fails when the hash depends on the order of the items or readers, or names readers
# when they cannot all be named.
def test_the_hash_is_of_the_sets() -> None:
    a = disclosure.preview_hash(_subject(items=(P, Q)), frozenset({"a", "b"}))
    b = disclosure.preview_hash(_subject(items=(Q, P)), frozenset({"B", "A"}))
    assert a == b
    assert disclosure.preview_hash(_subject(), None) != a
    assert disclosure.preview_hash(_subject(op="memory.set"), frozenset({"a", "b"})) != a


# Fails when a writer check of the target that cannot be verified refuses a preview or a
# confirm as the caller's: it refuses as writer not held, and the request is the server's.
# A target the caller does not write marks nothing.
@pytest.mark.parametrize(("reach", "marked"), [(None, True), (False, False)])
def test_an_unverified_writer_check_refuses_as_the_servers(
    monkeypatch: pytest.MonkeyPatch, reach: bool | None, marked: bool
) -> None:
    async def ready() -> bool:
        return True

    async def may(org: str, items: Any, *, decision: bool = False) -> bool:
        return True

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        assert (namespace, role) == ("eng", Role.WRITER)
        return reach

    monkeypatch.setattr(disclosure.labels, "per_item_ready", ready)
    monkeypatch.setattr(disclosure, "person_session", lambda: True)
    monkeypatch.setattr(disclosure, "may_disclose", may)
    monkeypatch.setattr(disclosure.authz, "row_reach", row_reach)
    for dry_run in (True, False):
        bag = request_work.RequestWork()
        with request_work.bind(bag), pytest.raises(AuthInsufficientError) as refused:
            _decide(_subject(), items=IDS, dry_run=dry_run, preview_sha256="0" * 64)
        assert refused.value.extra["reason"] == "disclosure_not_allowed"
        assert refused.value.message == disclosure.DISCLOSURE_WRITER_TEXT.format(target="eng")
        assert bag.answered_unverified is marked


# Fails when the checks run out of their order, or a refusal stores nothing but says the
# wrong thing: each case passes every check before the one it fails.
@pytest.mark.parametrize(
    ("fails", "raised", "detail"),
    [
        ("target", ValidationError, {"field": "disclosure.target"}),
        ("audience", AudiencePersonEntryError, {}),
        ("nothing", ValidationError, {"field": "disclosure"}),
        ("ready", OverloadedError, {"reason": "rollout_incomplete", "retry_after_s": 30}),
        ("session", AuthInsufficientError, {"reason": "disclosure_not_allowed"}),
        ("rights", AuthInsufficientError, {"reason": "disclosure_not_allowed"}),
        ("writes", AuthInsufficientError, {"reason": "disclosure_not_allowed"}),
    ],
)
def test_the_checks_refuse_in_order(
    world: World, fails: str, raised: type[Exception], detail: dict[str, Any]
) -> None:
    subject, target = _subject(), "eng"
    if fails == "target":
        target = "t"
        world.ready = world.session = world.rights = world.writes = False
    elif fails == "audience":
        subject = _subject(has_audience_entry=True, items=())
        world.ready = False
    elif fails == "nothing":
        subject = _subject(items=())
        world.ready = False
    elif fails == "ready":
        world.ready = world.session = False
    elif fails == "session":
        world.session = world.rights = False
    elif fails == "rights":
        world.rights = world.writes = False
    else:
        world.writes = False
    for dry_run in (True, False):
        with pytest.raises(raised) as refused:
            _decide(subject, target=target, items=IDS, dry_run=dry_run, preview_sha256="0" * 64)
        assert detail.items() <= refused.value.extra.items()
        assert "kb-docs" not in str(refused.value)


# Fails when a right that could not be read answers the rights 403 as the caller's: the
# preview and the confirm refuse it as a right not held, and the request is the server's.
# A right refused for sure marks nothing.
@pytest.mark.parametrize(("rights", "marked"), [(None, True), (False, False)])
def test_an_unread_right_refuses_as_the_servers(
    world: World, rights: bool | None, marked: bool
) -> None:
    world.rights = rights
    for dry_run in (True, False):
        bag = request_work.RequestWork()
        with request_work.bind(bag), pytest.raises(AuthInsufficientError) as refused:
            _decide(_subject(), items=IDS, dry_run=dry_run, preview_sha256="0" * 64)
        assert refused.value.extra["reason"] == "disclosure_not_allowed"
        assert bag.answered_unverified is marked


# Fails when a fact of the rights check that cannot be read answers as a right refused for
# sure, the sources' controls read last among them: the check could not decide.
@pytest.mark.parametrize("down", ["", "collections", "declassify", "sources"])
def test_a_rights_fact_that_cannot_be_read_answers_unread(
    monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    async def fail(*_: Any, **__: Any) -> Any:
        raise ConnectionError("store unreachable")

    async def owners(org: str, mirrors: Any, *, decision: bool = True) -> dict[str, str]:
        return {m: "kb" for m in mirrors}

    async def declassifies(org: str, collection: str) -> bool:
        return True

    async def admitted(org: str, items: Any) -> frozenset[ItemRef]:
        return frozenset(items)

    async def sources(org: str, items: Any, *, decision: bool = False) -> dict[ItemRef, Any]:
        return {i: disclosure.item_check.ItemSource("Plan", "wiki", True) for i in items}

    check = disclosure.item_check
    monkeypatch.setattr(check, "collections_of", fail if down == "collections" else owners)
    monkeypatch.setattr(disclosure, "_declassifies", fail if down == "declassify" else declassifies)
    monkeypatch.setattr(disclosure.namespace_labels, "items_admitted", admitted)
    monkeypatch.setattr(check, "sources_of", fail if down == "sources" else sources)
    held = asyncio.run(disclosure.may_disclose("acme", [P, Q], decision=True))
    assert held is (None if down else True)


# Fails when a disclosure stores its items or a kept entry.
def test_a_disclosed_label_keeps_its_namespaces_alone() -> None:
    label = label_rules.LabelSet(
        entries=("eng", "kb", "user:x@acme.example#kept"),
        reach_removed=("hr#3:declassify",),
        writer_rule="person",
        writer_kind="person",
        items=(P,),
        item_set_id=9,
    )
    stored = label_rules.disclosed_label(label)
    assert stored.entries == ("eng", "kb")
    assert stored.items == () and stored.item_set_id == 0


def _auth(**claims: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": "ana@acme.example",
        "org": "acme",
        "namespaces": ("eng",),
        "roles": (Role.WRITER,),
        "is_service_account": False,
        "token_id": "jti-1",
        "session_id": "s-1",
        "sign_in_client": sign_in_client.DASHBOARD,
    }
    return AuthInfo(**{**base, **claims})


def _as[T](auth: AuthInfo | None, call: Callable[[], T]) -> T:
    """`call` run with `auth` bound as the request's principal, in a context of its own."""

    def bound() -> T:
        context.set_current_auth(auth)
        return call()

    return contextvars.copy_context().run(bound)


# Fails when a call that is not a person's own dashboard session may disclose.
@pytest.mark.parametrize(
    ("claims", "allowed"),
    [
        ({}, True),
        ({"sign_in_client": ""}, False),
        ({"impersonated_by": "admin@acme.example"}, False),
        ({"is_service_account": True}, False),
        ({"credential_kind": "personal_agent"}, False),
        ({"act": "helper-bot", "credential_kind": "delegated"}, False),
    ],
)
def test_only_a_persons_own_dashboard_session_discloses(
    claims: dict[str, Any], allowed: bool
) -> None:
    assert _as(_auth(**claims), disclosure.person_session) is allowed


# Fails when auth off is refused, or a missing principal passes where auth is required.
@pytest.mark.parametrize("required", [False, True])
def test_without_a_principal_only_auth_off_discloses(
    monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    monkeypatch.setattr(type(disclosure.settings), "auth_actually_required", lambda _: required)
    assert _as(None, disclosure.person_session) is not required


# Fails when the declassify answer of one principal serves another in the same request.
def test_the_declassify_answer_is_the_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def declassifies(org: str, collection: str) -> bool:
        auth = context.current_auth()
        asked.append("" if auth is None else auth.subject)
        return auth is not None and auth.subject == "ana@acme.example"

    monkeypatch.setattr(disclosure.declassify, "declassifies", declassifies)

    async def both() -> list[bool]:
        answers = []
        for subject in ("ana@acme.example", "bo@acme.example"):
            context.set_current_auth(_auth(subject=subject))
            for _ in range(2):
                answers.append(await disclosure._declassifies("acme", "kb"))
        return answers

    assert contextvars.copy_context().run(asyncio.run, both()) == [True, True, False, False]
    assert asked == ["ana@acme.example", "bo@acme.example"]


def _label(*entries: str, items: tuple[ItemRef, ...] = (P,)) -> disclosure.label_rules.LabelSet:
    return disclosure.label_rules.LabelSet(
        entries=entries,
        reach_removed=(),
        writer_rule="person",
        writer_kind="person",
        items=items,
        item_set_id=9 if items else 0,
    )


# Fails when a write's settled label keeps its items or kept entry, or is stored after its
# revised version brought an item or an audience entry the decision did not see.
def test_a_settled_label_is_refused_when_the_version_moved() -> None:
    stored = disclosure.settled((P, Q), _label("eng", "user:ana@acme.example#kept"))
    assert stored.entries == ("eng",) and stored.items == ()
    z = ItemRef("kb-docs", "https://wiki.acme.example/z")
    with pytest.raises(PreconditionFailedError) as moved:
        disclosure.settled((P, Q), _label("eng", items=(P, z)))
    assert moved.value.extra["reason"] == "preview_changed"
    with pytest.raises(AudiencePersonEntryError):
        disclosure.settled((P, Q), _label("eng", "user:bo@acme.example"))


@pytest.fixture
def stored_sets(monkeypatch: pytest.MonkeyPatch) -> dict[int, tuple[ItemRef, ...]]:
    """Each item set stored in the ClickHouse store, by its id."""
    sets: dict[int, tuple[ItemRef, ...]] = {}

    async def insert_set(org: str, set_id: int, items: Any) -> None:
        sets[set_id] = tuple(sorted(items))

    monkeypatch.setattr(disclosure.labels.pg, "enabled", lambda: False)
    monkeypatch.setattr(disclosure.labels.label_item_sets, "insert_set", insert_set)
    return sets


# Fails when a confirm's record names its items' own set, whose id is a digest of their
# keys, or a set that was never stored.
def test_a_confirm_stores_its_items_under_a_random_id(
    stored_sets: dict[int, tuple[ItemRef, ...]],
) -> None:
    first = asyncio.run(disclosure.with_item_set(_subject()))
    second = asyncio.run(disclosure.with_item_set(_subject()))
    assert stored_sets == {first.item_set_id: (P, Q), second.item_set_id: (P, Q)}
    assert first.item_set_id != second.item_set_id
    assert label_scope.item_set_id((P, Q)) not in stored_sets


def _recorded(subject: disclosure.Subject) -> list[str]:
    """The degraded notes of `subject`'s record, run as a person's dashboard session."""

    async def run() -> list[str]:
        await disclosure.record(subject, {"memory_id": "m2", "namespace": "eng"})
        return degradations.current()

    return _as(_auth(), lambda: asyncio.run(run()))


# Fails when the audit row or the journal record of a confirm names an item, or holds
# anything derived from the items (their ids, their set's id, the preview hash) a reader
# could check a guessed item against: every viewer of the target reads them.
def test_the_record_names_no_item(
    monkeypatch: pytest.MonkeyPatch, stored_sets: dict[int, tuple[ItemRef, ...]]
) -> None:
    written: list[dict[str, Any]] = []

    async def emit(event: str, **fields: Any) -> str:
        written.append(fields["subject"])
        return "row-hash"

    async def journal(change: Any) -> None:
        written.append(change.body)

    monkeypatch.setattr(disclosure.audit, "emit_strict", emit)
    monkeypatch.setattr(disclosure.governance_journal, "record", journal)
    monkeypatch.setattr(type(disclosure.settings), "auth_actually_required", lambda _: True)
    subject = asyncio.run(disclosure.with_item_set(_subject()))
    assert _recorded(subject) == []
    audit_row, journal_body = written
    own = label_scope.item_set_id((P, Q))
    derived = (sha256_value(IDS), str(own), f"{own:x}", f"{own:016x}")
    for body in written:
        text = json.dumps(body)
        assert "kb-docs" not in text and "items" not in body and "preview_sha256" not in body
        assert not any(d in text for d in derived)
        assert (body["item_count"], body["item_set"]) == (2, str(subject.item_set_id))
    assert stored_sets[int(audit_row["item_set"])] == (P, Q)
    assert audit_row["person"] == "ana@acme.example" and "person" not in journal_body


# The row a disclosure was read from, as the read noted it for the request's audit rows: a
# kept row in `eng`'s shadow, whose label no viewer of `eng` but its person holds.
SOURCE = {
    "org": "acme",
    "namespace": "eng~derived",
    "memory_id": "m1",
    "memory_key": "deploy",
    "input_namespaces": ["kb#0", "user:ana@acme.example#kept"],
    "label_set_id": 77,
    "reach_removed": [],
}
NAMED = ["kb#0"]
NAMED_SET = label_scope.label_identity(NAMED, 0)


# Fails when a disclosure's audit row takes the label of the row it was read from, which
# the request noted under the ids the audit row names: a viewer of the target whom an
# item's list leaves out, for a kept row every one but its person, would never list it. It
# carries the published row's label alone: none for a copy stored in the target, the
# namespace entries of a row rewritten in place that still names one.
@pytest.mark.parametrize(
    ("published", "carried"),
    [
        ({"memory_id": "m2", "namespace": "eng"}, None),
        (
            {
                "memory_id": "m1",
                "namespace": "eng",
                "input_namespaces": NAMED,
                "label_set_id": NAMED_SET,
            },
            [
                {
                    "namespace": "eng~derived",
                    "input_namespaces": NAMED,
                    "label_set_id": NAMED_SET,
                    "reach_removed": [],
                }
            ],
        ),
    ],
)
def test_the_audit_row_carries_the_published_rows_label_alone(
    monkeypatch: pytest.MonkeyPatch, published: dict[str, Any], carried: Any
) -> None:
    stored: list[dict[str, Any]] = []

    class Client:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            stored.extend(rows)

    async def journal(change: Any) -> None:
        return None

    monkeypatch.setattr(disclosure.audit, "get_client", Client)
    monkeypatch.setattr(disclosure.governance_journal, "record", journal)
    monkeypatch.setattr(type(disclosure.settings), "auth_actually_required", lambda _: True)

    async def run() -> None:
        with request_work.bind(request_work.RequestWork()):
            audit_label.note(SOURCE)
            await disclosure.record(_subject(item_set_id=41), published)

    _as(_auth(), lambda: asyncio.run(run()))
    (row,) = stored
    subject = json.loads(row["subject"])
    assert (subject["memory_id"], subject["from_memory_id"]) == (published["memory_id"], "m1")
    assert subject.get(audit_label.FIELD) == carried


# Fails when a record that is not stored fails the confirm of a row already published, or
# leaves that unsaid: the audit row's insert raising still journals, a journal refused
# still counts, and the answer names what is missing.
@pytest.mark.parametrize("failing", ["audit", "journal"])
def test_a_record_not_stored_leaves_the_row_published(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    journalled: list[Any] = []

    async def emit(event: str, **fields: Any) -> str:
        if failing == "audit":
            raise ConnectionError("store unreachable")
        return "row-hash"

    async def journal(change: Any) -> None:
        if failing == "journal":
            raise GovernanceOutboxUnavailable()
        journalled.append(change)

    monkeypatch.setattr(disclosure.audit, "emit_strict", emit)
    monkeypatch.setattr(disclosure.governance_journal, "record", journal)
    monkeypatch.setattr(type(disclosure.settings), "auth_actually_required", lambda _: True)
    monkeypatch.setattr(disclosure.governance_journal, "FAILED", Counter())
    notes = _recorded(_subject(item_set_id=41))
    if failing == "audit":
        assert notes == ["disclosure: audit_row_unwritten"] and len(journalled) == 1
    else:
        assert notes == ["disclosure: journal_record_unwritten"]
        assert disclosure.governance_journal.FAILED["widening_after_write"] == 1


@dataclass
class NewWrite:
    """A memory.set with `disclosure` into `eng` whose checks pass: the preview `decide`
    answers (None for a confirm), what memory.set's path answers, and each step taken."""

    preview: DisclosurePreview | None = None
    out: Any = None
    steps: list[str] = field(default_factory=list)
    written: Any = None

    def send(self, **fields: Any) -> Any:
        from server.memory.api.models_crud import MemorySetInput
        from server.memory.app import write

        input = MemorySetInput(
            org="acme",
            namespace="eng",
            agent="a",
            memory_key="deploy",
            value="Ship Friday.",
            disclosure=Disclosure(target="eng", disclose_items=IDS[:1]),
            **fields,
        )
        return asyncio.run(write.handle_memory_set_op(input))


@pytest.fixture
def new_write(monkeypatch: pytest.MonkeyPatch) -> NewWrite:
    from server.memory.app import write

    w = NewWrite()

    async def label(input: Any, op: str) -> Any:
        return _label("eng")

    async def served(input: Any) -> None:
        return None

    async def decide(subject: Any, sent: Any, *, dry_run: bool, preview_sha256: Any) -> Any:
        return w.preview

    async def stored(subject: Any) -> Any:
        w.steps.append("stored")
        return subject

    async def set_(input: Any) -> Any:
        w.steps.append("dry run" if input.dry_run else "written")
        w.written = input
        return w.out

    async def record(subject: Any, published: Any) -> None:
        w.steps.append("recorded")

    monkeypatch.setattr(write, "_write_label", label)
    monkeypatch.setattr(write, "_served_version", served)
    monkeypatch.setattr(write, "handle_memory_set", set_)
    monkeypatch.setattr(disclosure, "decide", decide)
    monkeypatch.setattr(disclosure, "with_item_set", stored)
    monkeypatch.setattr(disclosure, "record", record)
    return w


# Fails when a new write's confirm that merged into a row the namespace already states,
# which stored nothing, is recorded or answered as published.
def test_a_new_write_that_merges_is_refused_with_nothing_recorded(new_write: NewWrite) -> None:
    from server.memory.api.models_crud import MemorySetOutput

    new_write.out = MemorySetOutput(version=0, noop=True, merged_into_key="deploy-day")
    with pytest.raises(PreconditionFailedError) as refused:
        new_write.send(preview_sha256="0" * 64)
    assert refused.value.extra["reason"] == "already_stated"
    assert refused.value.extra["memory_key"] == "deploy-day"
    assert new_write.steps == ["stored", "written"]


# Fails when a new write's receipt names a `derived_from` reference: the receipt of the
# published row carries no label, so every reader of the target lists it, a viewer the
# item's list leaves out too. The write keeps its label otherwise.
def test_a_new_writes_receipt_names_no_reference(
    new_write: NewWrite, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from server.memory.api.models_crud import MemorySetOutput
    from server.memory.app import labels, write

    sent = (IDS[0], "memory:eng/plan")

    async def label(input: Any, op: str) -> Any:
        return replace(_label("eng"), derived_from=sent)

    monkeypatch.setattr(write, "_write_label", label)
    new_write.out = MemorySetOutput(version=1)
    new_write.send(preview_sha256="0" * 64, derived_from=list(sent))
    receipt = labels.audit_fields(new_write.written._label)
    assert "derived_from" not in receipt
    assert new_write.written._label == _label("eng")
    assert new_write.steps == ["stored", "written", "recorded"]


# Fails when a new write's preview stores the copy of its items, which no record would
# then name, or writes or records anything: a dry run, and a call sent without its
# preview's hash, each answered from memory.set's dry run.
@pytest.mark.parametrize("fields", [{"dry_run": True, "preview_sha256": "0" * 64}, {}])
def test_a_new_writes_preview_stores_nothing(new_write: NewWrite, fields: dict[str, Any]) -> None:
    from server.memory.api.models_crud import MemorySetOutput

    new_write.preview = DisclosurePreview(item_count=1, preview_sha256="0" * 64)
    new_write.out = MemorySetOutput(version=0, dry_run=True)
    out = new_write.send(**fields)
    assert out.disclosure_preview == new_write.preview
    assert new_write.steps == ["dry run"]


# Fails when a new write sent as a proposal is disclosed: no reader is served a proposal
# until an admin accepts it, so its record would name a publication nobody reads. The
# preview and the confirm are refused before the write's label is read.
@pytest.mark.parametrize("fields", [{"dry_run": True}, {"preview_sha256": "0" * 64}])
def test_a_proposal_is_refused_with_nothing_read_or_recorded(
    new_write: NewWrite, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    from server.memory.app import write

    async def label(input: Any, op: str) -> Any:
        new_write.steps.append("label read")
        return _label("eng")

    monkeypatch.setattr(write, "_write_label", label)
    with pytest.raises(ValidationError) as refused:
        new_write.send(proposed=True, **fields)
    assert refused.value.extra["field"] == "proposed"
    assert new_write.steps == []


# Fails when a disclosure the namespace's review rule holds is stored as a proposal: no
# reader is served it, yet its record would name it as published. A person who is no admin
# of a namespace whose writers propose is refused, the preview too, and the write is not
# made a proposal; an admin of it, and a namespace with no rule, are not held.
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_disclosure_the_review_rule_would_hold_is_refused(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    from types import SimpleNamespace

    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write
    from server.memory.domain import review_policy
    from server.memory.store import review_gate

    rules = {"eng": review_policy.NamespaceRules(writer_proposals="required")}
    admin = False

    async def read(_ch: Any, org: str, namespaces: Any) -> dict[str, Any]:
        return {n: rules.get(n, review_policy.NamespaceRules()) for n in namespaces}

    async def own_admin(org: str, namespace: str) -> bool:
        return admin

    monkeypatch.setattr(review_gate, "_writer", lambda: "human:ana@acme.example")
    monkeypatch.setattr(review_gate, "_own_admin", own_admin)
    monkeypatch.setattr(review_gate, "read", read)

    def w() -> Any:
        sent = MemorySetInput(
            org="acme", namespace="eng", agent="a", memory_key="deploy", value="v", dry_run=dry_run
        )
        sent._disclosed = (P,)
        return SimpleNamespace(input=sent, existing=None, restated=False, label=None)

    held = w()
    with pytest.raises(AuthInsufficientError) as refused:
        asyncio.run(write._review_outcome(held, None))
    assert refused.value.extra["reason"] == "review_required"
    assert refused.value.message == disclosure.HELD_TEXT
    assert held.input.proposed is False
    admin = True
    assert asyncio.run(write._review_outcome(w(), None)) == ""
    admin = False
    rules.clear()
    assert asyncio.run(write._review_outcome(w(), None)) == ""
