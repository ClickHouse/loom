"""Who reviews a per-item decision. Against a live server: the worklist kind of the
private decisions whose owner can no longer read them is listed to a reader of the
collection, since a person who took part in an item reviews its decisions below writer,
and names no person or decision; the queue's `owner_unadmitted` kind answers a reader
with the decisions they review, none on a collection with no per-item decisions, and
counts the decisions no one may review only for an admin. Those cases skip on a server
that does not require sign-in, where every request is one person's.

On the real schema, in this process: a decision mined from a thread of a chat source's
private channel lives in the collection's mirror. A writer of the collection the
channel's list leaves out is answered as for a missing decision; a viewer who took part
in the thread corrects its owner as a participant, and once taken off the channel is
answered as for a missing decision. The audit row of a participant's review names the
decision's key and the thread by a keyed hash of its address, and is listed to that
participant alone, no writer the list leaves out, until the list stops admitting them. A
decision no writer and no participant the list admits may review is left out of a
member's default view and `discussion_decision` count, listed under its `memory_key`
with every action refused `no_reviewer`, and counted for an admin with no row; a
participant with no grant on the collection is no reviewer. An owner the list refuses at
the write is stored as a name alone, with no person key, owner tag or served address; an
owner taken off the channel after the write is served as a name alone, found by no
`owner` filter and no longer in their `participant_mine`, and is listed under
`owner_unadmitted`, and counted by the worklist kind, to the channel's reviewers alone
until one of them sets a new owner, a correction of another field keeping the owner as
stored. An owner whose account was deactivated is listed under `owner_inactive` to a
viewer who took part in the thread, and to no viewer who did not and no writer the list
leaves out, until that viewer sets a new owner. These skip without LOOM_CH_HOST.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from server.core.errors import AuthInsufficientError, NotFoundError, PreconditionFailedError
from server.knowledge.domain.access_list import AccessList
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
from server.operations.base import Role
from tests.integration import _mirrored_copy
from tests.integration import _reviews as rv
from tests.integration._resources import grant_row, grant_rows, register_rows, unique_org
from tests.integration.test_copy_rules_stored import needs_sign_in, ok, person

KIND = "decision_owner_unadmitted"
INACTIVE = "decision_owner_inactive"


def _world(base: str) -> tuple[str, str]:
    """An org with one collection, holding one memory so it is registered."""
    needs_sign_in(base)
    org, ns = unique_org("per-item-review"), f"pr-{uuid.uuid4().hex[:6]}"
    admin = person(org, [ns], "admin", "admin")
    ok(
        base,
        admin,
        "memory.set",
        {"org": org, "namespace": ns, "agent": "ui", "memory_key": "plan", "value": "Ship."},
    )
    return org, ns


def test_the_kind_is_listed_to_a_reader_and_names_no_one(control_plane_url: str) -> None:
    """A viewer of the collection is listed the kind, not refused it for their role, and a
    collection with no per-item decisions answers no entry."""
    org, ns = _world(control_plane_url)
    viewer = person(org, [ns], "viewer", "viewer")
    request = {"org": org, "namespace": ns, "kinds": [KIND]}
    badge = ok(control_plane_url, viewer, "namespace.worklist", {**request, "count_only": True})
    assert badge["not_listed"] == []
    assert [(k["kind"], k["total"]) for k in badge["kinds"]] == [(KIND, 0)]
    listed = ok(control_plane_url, viewer, "namespace.worklist", request)
    assert KIND not in [n["kind"] for n in listed["not_listed"]]
    assert [e for e in listed["entries"] if e["kind"] == KIND] == []
    (kind,) = [k for k in listed["kinds"] if k["kind"] == KIND]
    assert (kind["total"], kind["settle_op"], kind["settle_role"]) == (
        0,
        "decision.review",
        "writer",
    )


def test_the_queue_lists_the_kind_to_a_reader_and_counts_unreviewed_for_an_admin(
    control_plane_url: str,
) -> None:
    """The queue's `owner_unadmitted` kind answers a viewer, with none on a collection with
    no per-item decisions, and `no_reviewer_count` is 0 for every caller there."""
    org, ns = _world(control_plane_url)
    for role in ("viewer", "writer", "admin"):
        token = person(org, [ns], role, role)
        listed = ok(
            control_plane_url,
            token,
            "decision.review_queue",
            {"org": org, "namespace": ns, "kind": "owner_unadmitted"},
        )
        assert (listed["rows"], listed["total"]) == ([], 0), role
        default = ok(
            control_plane_url, token, "decision.review_queue", {"org": org, "namespace": ns}
        )
        assert default["no_reviewer_count"] == 0, role


# The people of the in-process cases, each an account holding their address verified.
ANA, BO, CAL, DEE, WES, ADA = (
    f"{name}@example.com" for name in ("ana", "bo", "cal", "dee", "wes", "ada")
)
# How the extractor's copy of a chat thread says where it came from (`lineage.origin_of`).
_THREAD = {"source_kind": "slack", "source_item_type": "slack_thread"}
# The review actions these cases take.
type _Action = Literal["confirm", "correct"]


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org on a server that requires a token, with this process's client
    connected, the fake model chosen on purpose and every replica on this build's
    migrations, so per-item decisions are mined and read through their items' lists."""
    from server.core import instances
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    rv.open_fleet(monkeypatch)
    return unique_org("per-item-review")


@dataclass
class _Channel:
    """A collection whose chat source copies one thread of a private channel into its
    mirror."""

    org: str
    collection: str
    copy: _mirrored_copy.MirroredCopy

    @property
    def mirror(self) -> str:
        return self.copy.mirror


@contextlib.contextmanager
def _request(c: _Channel, subject: str, role: Role) -> Iterator[None]:
    """Run the block as one request of a person signed in as `subject`, in a session of
    their own, with `role` on the collection: a reader whose access lists are read."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import request_work

    auth = AuthInfo(
        subject=subject,
        org=c.org,
        namespaces=(c.collection,),
        roles=(role,),
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    with request_work.bind(request_work.begin()):
        set_current_auth(auth)
        try:
            yield
        finally:
            set_current_auth(None)


async def _channel(
    org: str,
    roles: Mapping[str, Role],
    *,
    members: Sequence[str],
    took_part: Sequence[str] = (),
    ungranted: Sequence[str] = (),
) -> _Channel:
    """A collection granting each person of `roles` their role, holding a private
    channel's thread whose list admits `members` and whose turn map records `took_part`
    as its participants (none when empty). The people of `ungranted` hold an account and
    no grant on the collection."""
    from server.core.ch import get_client
    from server.knowledge.domain.discussion import Participant, TurnMap
    from server.knowledge.store import discussion_turns

    collection = f"chat-{uuid.uuid4().hex[:6]}"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(
        get_client(),
        [
            {**account, "namespace": f"home-{uuid.uuid4().hex[:8]}", "owner_email": email}
            | {"contact_email": email}
            for email in [*roles, *ungranted]
        ],
    )
    await grant_rows(
        get_client(),
        [grant_row(org, collection, email, role.name.lower()) for email, role in roles.items()],
    )
    copy = await _mirrored_copy.install_container(
        org, collection, "We ship the export on Friday.", AccessList(emails=tuple(members))
    )
    if took_part:
        doc = SimpleNamespace(
            org=org,
            namespace=copy.mirror,
            agent="-",
            user_id="-",
            session_id="-",
            source_uri=copy.uri,
            revision=0,
            doc_id=copy.row["doc_id"],
        )
        people = tuple(
            Participant(e.split("@")[0], e, f"U{n}", email_verified=True)
            for n, e in enumerate(took_part)
        )
        turns = TurnMap("chat", "slack_thread", None, "turn", None, "", "", people, (), (), False)
        await discussion_turns.write_turn_maps([(doc, turns)])
    return _Channel(org, collection, copy)


async def _mined(
    c: _Channel, *, owner: str = "", alternatives: tuple[str, ...] = ()
) -> tuple[str, str, list[str]]:
    """A decision the extractor mined from the channel's thread into the mirror, naming
    `owner`, with its live edge; its key, its memory id and the people fields the write
    stored as a name alone."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app import decision_lineage
    from server.memory.app.decision import handle_decision_record
    from server.memory.domain.decision_provenance import DecisionProvenance
    from server.memory.domain.decision_scope import item_scope
    from server.memory.domain.provenance import pipeline_actor
    from server.memory.store import memory_rows_by_identity_keys

    item = uuid.uuid4().hex[:10]
    outcome = f"Ship the export of {item} on Friday."
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=c.org,
                namespace=c.mirror,
                agent=EXTRACTOR_AGENT,
                category="release",
                scenario=f"export ship date {item}",
                reasoning="The customer demo is on Monday.",
                outcome=outcome,
                confidence=0.5,
                source_class="derived",
                source_resource_id=f"knowledge:{c.mirror}/{c.copy.uri}#Release",
                owner=owner,
                alternatives=list(alternatives),
            ),
            provenance=DecisionProvenance(),
            scope=item_scope(c.collection, c.mirror, "", c.copy.uri),
            origin_item=c.copy.uri,
        )
    key = str(out.memory_key)
    ident = (c.org, c.mirror, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    edge = decision_lineage.fresh_edge(
        c.org,
        row,
        doc_namespace=c.mirror,
        source_uri=c.copy.uri,
        section="Release",
        doc_revision=0,
        doc_metadata=_THREAD,
        quotes=[Quote(outcome, None, "", None, None, None, "")],
        check_flags=(),
        widened=True,
    )
    await decision_lineage.record_mined(c.org, [(row, edge)])
    return key, str(row.memory_id), out.people.unlinked


def _input(c: _Channel, mid: str, action: _Action, **body: Any) -> Any:
    """The `decision.review` input of `action` on the per-item decision `mid`, sent in the
    collection."""
    from server.memory.api.models_decision import DecisionReviewInput

    return DecisionReviewInput(
        org=c.org, namespace=c.collection, memory_id=mid, action=action, **body
    )


async def _review(
    c: _Channel, mid: str, action: _Action, subject: str, role: Role, **body: Any
) -> Any:
    """`decision.review` of the per-item decision `mid` as `subject` with `role` on the
    collection, naming the content its head holds now."""
    from server.memory.app.decision_review import handle_decision_review

    sha = await rv.sha(c.org, c.mirror, mid)
    with _request(c, subject, role):
        return await handle_decision_review(_input(c, mid, action, if_match_sha256=sha, **body))


async def _queue(c: _Channel, subject: str, role: Role, **filters: Any) -> Any:
    """The first page of `decision.review_queue` of the collection as `subject` with
    `role` on it."""
    from server.memory.api.models_decision import DecisionReviewQueueInput
    from server.memory.app.review_queue import handle_decision_review_queue

    with _request(c, subject, role):
        return await handle_decision_review_queue(
            DecisionReviewQueueInput(org=c.org, namespace=c.collection, limit=50, **filters)
        )


async def _worklist(c: _Channel, subject: str, role: Role, kind: str) -> Any:
    """`namespace.worklist` of the collection's `kind` as `subject` with `role` on it."""
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app.namespace_worklist import handle_namespace_worklist

    with _request(c, subject, role):
        return await handle_namespace_worklist(
            NamespaceWorklistInput(org=c.org, namespace=c.collection, kinds=[kind], limit=100)
        )


async def _entries(c: _Channel, subject: str, role: Role, kind: str = KIND) -> list[Any]:
    """The `kind` entries `namespace.worklist` lists `subject`."""
    return [e for e in (await _worklist(c, subject, role, kind)).entries if e.kind == kind]


async def _owned_by(c: _Channel, subject: str, role: Role, owner: str) -> list[str]:
    """The keys of the collection's per-item decisions `memory.list` serves `subject`
    under the `owner` filter, folded in as `include_per_item: true` folds them."""
    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import handle_memory_list

    inp = MemoryListInput(
        org=c.org, namespace=c.collection, agent=EXTRACTOR_AGENT, mirror_cursor="", owner=owner
    )
    with (
        _request(c, subject, role),
        per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
    ):
        out = await handle_memory_list(inp)
    return [e.memory_key for e in out.entries]


async def _people_records(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, c: _Channel, *emails: str
) -> None:
    """A person record in the collection for each of `emails`, under a test entity key,
    from which a reader of the collection is served a linked person's address."""
    from server.memory.app import entity_read
    from tests.integration import _entity_person

    async def opened(*_: Any) -> bool:
        return True

    _entity_person.open_entity_writes(monkeypatch)
    monkeypatch.setattr(entity_read, "fleet_at_cached", opened)
    _entity_person.register(ch_client, c.org, c.collection)
    for email in emails:
        handle = email.partition("@")[0]
        await _entity_person.put(c.org, c.collection, "catalog:hr/list", handle, email=[email])


@contextlib.asynccontextmanager
async def _deactivated(email: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """`email`'s account deactivated for the block, as the SCIM token's PATCH does
    (`scim.update`); the SCIM user and the revocation it wrote are removed after, since
    neither names the org the run purges."""
    from server.auth import account_lifecycle, revocation, scim
    from server.core import governance_journal
    from server.core.ch import get_client
    from server.knowledge.app.connected_accounts import stop_subjects
    from server.memory.app import decision_owners

    async def no_wait(cutoff: Any) -> None:
        return None

    def forget_departed() -> None:
        # The directory read is kept for a refresh: this process reads it again now.
        for kept in (decision_owners._departed, decision_owners._inactive, decision_owners._keys):
            kept.clear()

    monkeypatch.setattr(revocation, "wait_out", no_wait)
    # A direct call needs the downstream cleanup the HTTP root binds.
    monkeypatch.setattr(account_lifecycle, "_stopper", stop_subjects)
    user = str((await scim.create(email, email, active=True, emails=[]))["id"])
    try:
        await scim.update(user, active=False)
        forget_departed()
        yield
    finally:
        with governance_journal.ungoverned("the test's own SCIM user removed"):
            for table, column, value in (
                ("scim_users", "id", user),
                ("revoked_tokens", "jti", revocation.SCIM_PREFIX + email),
            ):
                await get_client().execute(
                    f"ALTER TABLE loom.{table} DELETE WHERE {column} = {{v:String}}"
                    " SETTINGS mutations_sync = 2",
                    params={"v": value},
                )
        forget_departed()


async def _owner(c: _Channel, key: str, mid: str) -> tuple[str, tuple[str, ...], list[str]]:
    """The stored owner of the decision `key`: its name and person keys on the active
    record, and the owner tags its row carries."""
    from server.memory.app.decisions import parse_record_json
    from server.memory.domain.decision_people import read_people
    from server.memory.store.records import active_decision_records

    (active,) = await active_decision_records(c.org, c.mirror, [key])
    owner = read_people(parse_record_json(active.record_json), writer_agent="").owner
    tags = [t for t in (await rv.head(c.org, c.mirror, mid)).tags if t.startswith(OWNER_TAG)]
    return (owner.name, owner.keys, tags) if owner is not None else ("", (), tags)


async def test_only_a_current_reviewer_gets_the_text_for_an_edit(org: str) -> None:
    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.api.models_decision import CorrectFields
    from server.memory.app.handlers import handle_memory_get_by_id_op

    roles = {ANA: Role.VIEWER, CAL: Role.VIEWER, WES: Role.WRITER}
    c = await _channel(org, roles, members=[ANA, CAL], took_part=[ANA])
    alternatives = ("Keep both plans", "Delay the export")
    key, mid, _ = await _mined(c, alternatives=alternatives)

    async def read(subject: str, *, editing: bool = True) -> dict[str, Any]:
        inp = MemoryGetByIdInput(org=org, memory_id=mid, include_review_text=editing)
        with (
            _request(c, subject, roles[subject]),
            per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
        ):
            return (await handle_memory_get_by_id_op(inp)).model_dump(mode="json")

    assert "review_text" not in await read(ANA, editing=False)
    participant = await read(ANA)
    assert participant["namespace"] == c.collection and participant["memory_key"] == key
    assert participant["access"] == "per_item" and "correct" in participant["review_actions"]
    assert participant["review_text"] == {
        "outcome": participant["quote"]["text"],
        "reasoning": "The customer demo is on Monday.",
        "alternatives": list(alternatives),
    }
    reader = await read(CAL)
    assert reader["found"] and "review_text" not in reader
    writer = await read(WES)
    assert not writer["found"] and "review_text" not in writer

    guard = participant["version_text"]
    assert guard == str(participant["version"])
    stamp = participant["review_record_version"]
    assert len(stamp) == 64 and set(stamp) <= set("0123456789abcdef")
    assert "review_record_version" not in await read(ANA, editing=False)
    assert "review_record_version" not in writer
    changed = await _review(
        c,
        mid,
        "correct",
        ANA,
        Role.VIEWER,
        fields=CorrectFields(owner=ANA),
        if_version=guard,
        if_record_version=stamp,
    )
    after = await read(ANA)
    assert changed.changed and (await _owner(c, key, mid))[0] == ANA
    assert after["review_text"] == participant["review_text"]
    assert after["content_sha256"] == participant["content_sha256"]
    assert after["version_text"] != guard
    assert after["review_record_version"] != stamp
    for dry in (True, False):
        with pytest.raises(PreconditionFailedError):
            await _review(
                c,
                mid,
                "correct",
                ANA,
                Role.VIEWER,
                fields=CorrectFields(owner=ANA),
                if_version=after["version_text"],
                if_record_version=stamp,
                dry_run=dry,
            )
        with pytest.raises(PreconditionFailedError):
            await _review(
                c,
                mid,
                "correct",
                ANA,
                Role.VIEWER,
                fields=CorrectFields(owner=CAL),
                if_version=guard,
                dry_run=dry,
            )
    assert (await _owner(c, key, mid))[0] == ANA
    assert (await read(ANA))["version_text"] == after["version_text"]

    await _mirrored_copy.set_access(c.copy, AccessList(emails=(CAL,)))
    removed = await read(ANA)
    assert not removed["found"] and "review_text" not in removed


async def test_a_writer_off_the_list_is_answered_not_found_and_a_participant_reviews(
    org: str,
) -> None:
    """Fails when a writer of the collection whom the channel's list leaves out is told
    the decision exists, when a viewer who took part in the thread cannot correct its owner
    or is not named as reviewing it by the participant rule (on the answer and on its audit
    subject), when the correction does not land on the decision in the mirror, or when
    that viewer, taken off the channel, may still confirm it."""
    from server.memory.api.models_decision import CorrectFields
    from server.memory.app.decision_review import review_audit_subject
    from server.memory.app.decision_review_rights import PARTICIPANT

    roles = {ANA: Role.VIEWER, BO: Role.VIEWER, WES: Role.WRITER}
    c = await _channel(org, roles, members=[ANA, BO], took_part=[ANA, BO])
    key, mid, _ = await _mined(c)

    with pytest.raises(NotFoundError):
        await _review(c, mid, "confirm", WES, Role.WRITER)

    fields = CorrectFields(owner=BO)
    out = await _review(c, mid, "correct", ANA, Role.VIEWER, fields=fields)
    assert (out.namespace, out.review_rule) == (c.collection, PARTICIPANT)
    audited = review_audit_subject(_input(c, mid, "correct", fields=fields), out.model_dump())
    assert audited["review_rule"] == PARTICIPANT
    name, keys, tags = await _owner(c, key, mid)
    assert (name, bool(keys), bool(tags)) == (BO, True, True)

    await _mirrored_copy.set_access(c.copy, AccessList(emails=(BO,)))
    with pytest.raises(NotFoundError):
        await _review(c, mid, "confirm", ANA, Role.VIEWER)


async def _audited_review(
    c: _Channel, mid: str, action: _Action, subject: str, role: Role, **body: Any
) -> tuple[Any, str]:
    """`_review`, with the subject of the audit row the transport files for it, as the row
    stores it, built in the review's own request."""
    from server.memory.app.decision_review import handle_decision_review, review_audit_subject
    from server.observability.audit import audit_row

    sha = await rv.sha(c.org, c.mirror, mid)
    inp = _input(c, mid, action, if_match_sha256=sha, **body)
    with _request(c, subject, role):
        out = await handle_decision_review(inp)
        fields = review_audit_subject(inp, out.model_dump(mode="json"))
        row = audit_row("decision.review", c.org, out.namespace, subject, fields)
    return out, str(row["subject"])


async def _listed(c: _Channel, stored: str, subject: str, role: Role) -> bool:
    """Whether the audit readers serve the stored audit subject `stored` to `subject` with
    `role` on the collection, in a request bound as the transport binds `audit.list`."""
    from server.core import audit_label, per_item_scope
    from server.core.per_item_scope import RequestFacts

    scope = per_item_scope.resolve(None, None, RequestFacts(op="audit.list", transport="http"))
    with _request(c, subject, role), per_item_scope.bound(scope):
        return (await audit_label.served(c.org, [stored]))[0]


async def test_a_per_item_review_s_audit_row_is_listed_only_to_a_reader_the_list_admits(
    org: str,
) -> None:
    """Fails when the audit row of a participant's review of a per-item decision, filed
    under the collection, does not name the decision's key and the thread it governs from
    by a keyed hash of its address, or holds that address; when it is listed to a writer of
    the collection the channel's list leaves out, who would read the decision's id, its
    reviewer and when; or when it is not listed to the participant, or still is once the
    list no longer admits them."""
    import json

    from server.core import audit_label
    from server.memory.app.decision_mirror import item_hmac
    from server.memory.app.decision_review_rights import PARTICIPANT

    c = await _channel(org, {ANA: Role.VIEWER, WES: Role.WRITER}, members=[ANA], took_part=[ANA])
    key, mid, _ = await _mined(c)

    out, stored = await _audited_review(c, mid, "confirm", ANA, Role.VIEWER)
    assert (out.namespace, out.review_rule) == (c.collection, PARTICIPANT)
    subject = json.loads(stored)
    assert (subject["memory_id"], subject["memory_key"]) == (mid, key)
    assert subject[audit_label.FIELD] == [
        audit_label.item_entry(c.collection, c.mirror, item_hmac(c.mirror, c.copy.uri))
    ]
    assert c.copy.uri not in stored
    assert not await _listed(c, stored, WES, Role.WRITER)
    assert await _listed(c, stored, ANA, Role.VIEWER)

    await _mirrored_copy.set_access(c.copy, AccessList(emails=(CAL,)))
    assert not await _listed(c, stored, ANA, Role.VIEWER)


async def test_a_decision_no_one_may_review_is_counted_for_an_admin_alone(org: str) -> None:
    """Fails when a decision whose list admits neither a writer of the collection nor a
    participant is listed in a member's default view or counted in their
    `discussion_decision` kind, is not listed under its `memory_key` with every action
    refused `no_reviewer`, can be confirmed by that member, or is not counted for an admin
    the list leaves out, who reads no row of it."""
    roles = {CAL: Role.VIEWER, WES: Role.WRITER, ADA: Role.ADMIN}
    c = await _channel(org, roles, members=[CAL])
    key, mid, _ = await _mined(c)

    default = await _queue(c, CAL, Role.VIEWER)
    assert mid not in rv.ids(default.rows)
    assert default.no_reviewer_count == 0
    counted = await _worklist(c, CAL, Role.VIEWER, "discussion_decision")
    assert [k.total for k in counted.kinds if k.kind == "discussion_decision"] == [0]
    assert mid not in [e.ref for e in counted.entries]
    (row,) = (await _queue(c, CAL, Role.VIEWER, memory_key=key)).rows
    assert row.memory_id == mid
    assert row.review_actions == []
    assert set(row.review_refusals.values()) == {"no_reviewer"}, row.review_refusals
    with pytest.raises(AuthInsufficientError) as refused:
        await _review(c, mid, "confirm", CAL, Role.VIEWER)
    assert refused.value.extra["reason"] == "no_reviewer"

    admin = await _queue(c, ADA, Role.ADMIN)
    assert (admin.no_reviewer_count, rv.ids(admin.rows)) == (1, [])
    assert (await _queue(c, WES, Role.WRITER)).no_reviewer_count == 0


async def test_a_participant_who_does_not_read_the_collection_is_no_reviewer(
    org: str,
) -> None:
    """Fails when a person who took part in the thread and whom the channel's list admits,
    but who holds no grant on the collection and so cannot read the decision, keeps it in
    a member's default view rather than leaving it to no reviewer, counted for an admin."""
    roles = {CAL: Role.VIEWER, ADA: Role.ADMIN}
    c = await _channel(org, roles, members=[CAL, DEE], took_part=[DEE], ungranted=[DEE])
    key, mid, _ = await _mined(c)

    assert mid not in rv.ids((await _queue(c, CAL, Role.VIEWER)).rows)
    (row,) = (await _queue(c, CAL, Role.VIEWER, memory_key=key)).rows
    assert set(row.review_refusals.values()) == {"no_reviewer"}, row.review_refusals
    assert (await _queue(c, ADA, Role.ADMIN)).no_reviewer_count == 1


async def test_an_owner_the_list_refuses_is_a_name_alone_until_a_member_reassigns(
    org: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an owner the channel's list refuses at the write keeps a person key or
    an owner tag or is served an address, when an owner taken off the channel after the
    write is still served with an address, found by the `owner` filter or kept in their
    `participant_mine`, when that decision is not listed under `owner_unadmitted` to a
    member who took part, when the worklist kind's count is not those rows, when a writer
    the list leaves out is listed either, when a correction of the outcome alone unlinks
    the owner or ends the listing, or when the entry stays once the member sets a new
    owner. An owner the write stored as a name alone names no person a read can judge, so
    no list holds that decision under `owner_unadmitted`."""
    from server.memory.api.models_decision import CorrectFields

    roles = {ANA: Role.VIEWER, BO: Role.VIEWER, DEE: Role.VIEWER, WES: Role.WRITER}
    c = await _channel(org, roles, members=[ANA, BO], took_part=[ANA, BO])
    # BO's and DEE's person records in the collection, which a reader's address reads.
    await _people_records(ch_client, monkeypatch, c, BO, DEE)
    refused_key, refused_mid, unlinked = await _mined(c, owner=DEE)
    assert unlinked == ["owner"]
    assert await _owner(c, refused_key, refused_mid) == (DEE, (), [])
    (row,) = (await _queue(c, ANA, Role.VIEWER, memory_key=refused_key)).rows
    assert (row.owner, row.owner_address) == (DEE, None)
    key, mid, unlinked = await _mined(c, owner=BO)
    name, keys, tags = await _owner(c, key, mid)
    assert (unlinked, name, bool(keys), bool(tags)) == ([], BO, True, True)
    # Neither the name alone stored for DEE nor BO, whom the list admits, is listed.
    assert (await _queue(c, ANA, Role.VIEWER, kind="owner_unadmitted")).rows == []
    (row,) = (await _queue(c, ANA, Role.VIEWER, memory_key=key)).rows
    assert (row.owner, bool(row.owner_address)) == (BO, True)
    assert await _owned_by(c, ANA, Role.VIEWER, BO) == [key]
    assert mid in rv.ids((await _queue(c, BO, Role.VIEWER, participant_mine=True)).rows)

    await _mirrored_copy.set_access(c.copy, AccessList(emails=(ANA,)))
    (row,) = (await _queue(c, ANA, Role.VIEWER, memory_key=key)).rows
    assert (row.owner, row.owner_address) == (BO, None)
    assert await _owned_by(c, ANA, Role.VIEWER, BO) == []
    assert (await _queue(c, BO, Role.VIEWER, participant_mine=True)).rows == []
    listed = await _queue(c, ANA, Role.VIEWER, kind="owner_unadmitted")
    assert rv.ids(listed.rows) == [mid]
    (entry,) = await _entries(c, ANA, Role.VIEWER)
    assert (entry.open_count, entry.state) == (len(listed.rows), "open")
    assert (await _queue(c, WES, Role.WRITER, kind="owner_unadmitted")).rows == []
    assert await _entries(c, WES, Role.WRITER) == []

    # A correction of another field keeps the owner as stored, still waiting for a new one.
    fields = CorrectFields(outcome="Ship the export on Monday.")
    await _review(c, mid, "correct", ANA, Role.VIEWER, fields=fields)
    name, keys, tags = await _owner(c, key, mid)
    assert (name, bool(keys), bool(tags)) == (BO, True, True)
    listed = await _queue(c, ANA, Role.VIEWER, kind="owner_unadmitted")
    assert rv.ids(listed.rows) == [mid]

    await _review(c, mid, "correct", ANA, Role.VIEWER, fields=CorrectFields(owner=ANA))
    assert (await _queue(c, ANA, Role.VIEWER, kind="owner_unadmitted")).rows == []
    assert await _entries(c, ANA, Role.VIEWER) == []


async def test_an_owner_who_left_is_listed_to_a_member_who_took_part_alone(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a per-item decision whose owner's account was deactivated is not listed
    under `decision_owner_inactive`, and under `kind=owner_inactive`, to a viewer the
    channel's list admits who took part in the thread, when a viewer of the channel who
    took no part or a writer of the collection the list leaves out is listed either, or
    when the entry stays once that member sets a new owner."""
    from server.core import pg
    from server.memory.api.models_decision import CorrectFields

    if pg.enabled():
        pytest.skip("the owners count reads ClickHouse's memory rows")
    # The run's own address: a SCIM user and its deactivation are the cell's, not the org's.
    gone = f"own-{uuid.uuid4().hex[:10]}@example.com"
    roles = {ANA: Role.VIEWER, CAL: Role.VIEWER, gone: Role.VIEWER, WES: Role.WRITER}
    c = await _channel(org, roles, members=[ANA, CAL, gone], took_part=[ANA, gone])
    key, mid, _ = await _mined(c, owner=gone)
    _, keys, tags = await _owner(c, key, mid)
    assert keys and tags

    async with _deactivated(gone, monkeypatch):
        (entry,) = await _entries(c, ANA, Role.VIEWER, INACTIVE)
        assert (entry.open_count, entry.ref) == (1, mid)
        assert rv.ids((await _queue(c, ANA, Role.VIEWER, kind="owner_inactive")).rows) == [mid]
        for subject, role in ((CAL, Role.VIEWER), (WES, Role.WRITER)):
            assert await _entries(c, subject, role, INACTIVE) == [], subject
            assert (await _queue(c, subject, role, kind="owner_inactive")).rows == [], subject

        await _review(c, mid, "correct", ANA, Role.VIEWER, fields=CorrectFields(owner=ANA))
        assert await _entries(c, ANA, Role.VIEWER, INACTIVE) == []
