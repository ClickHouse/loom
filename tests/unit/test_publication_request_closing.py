"""How a publication request opens and closes (`server/memory/app/publish_requests.py`): only
the row's person, on their own call, opens one, and only once every live replica withdraws
requests on a revision; it pins the version by its label set and content hash, and two calls
that read the same last request open the same one. A revision with other content or another
label set withdraws it once the revision lands, a disclosure's copy leaves the requests to
its own target for the disclosure to publish, and a kept row's tombstone closes them as
gone; a close that fails after what it follows landed is logged and left, and a ClickHouse
close stores only the requests it reads open, above the version an open request is stored at.
A call on an open request's version asked of other people opens it anew, a call answers the
row's open request on another version as withdrawn and closes it only when it opens the
next, so a dry run and a refused call store nothing, and a dry run naming no target names
who could publish the row to its open request's target. Only the holder's own call declines,
and it reads its request first, then the requests naming the caller for every id, so a
decline of a request that cannot be read fails. The worklist's cap is the cap of the read of
every request naming the caller, and the Requests view lists every request naming the caller,
reading the rows of one shadow in one read and their items in one read. The Requests view and
the worklist leave out a request whose row's live head is not the version it names, and close
it in one close, list one a sequentially consistent read finds on its version, and the
worklist leaves out a declined request whose row has no live head kept for its person. It
lists a declined request only where a request finds the row by its id: not beside a copy
stored in the row's target under the row's id that is not older and that its person's label
scope admits, nor for a kept head that scope leaves out, which, of the heads whose label set
carries items, is every one for a call served no per-item row and each that another actor
wrote for a call served its own, nor in a soft-deleted namespace, in one read of the shadow's
heads and one of the target's, and the read of the declined requests says when it stopped at
its cap, whatever namespace those name. The list fails while the soft-deleted namespaces
cannot be read, reads them only for a page that holds a declined request of the namespace,
and builds the namespace's label scope only where a head is kept for its person. On a request
bound as a transport binds one, memory.publish_request finds the rows the list names. A
request finds a row kept for its caller alone: none kept for another person or a writer
identity, shared, of no label set, or stored under a target's own name. A check of a holder
whose facts cannot be read admits no one and marks the reply the server's. A request
ClickHouse stores carries every column of its table but the version a close leaves to the
table."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels
from server.auth.namespace_labels import OpenRequest, Requested
from server.core import ch, naming, per_item_scope, request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LabelTooWideError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, Rows
from server.memory.api.models_publish import MemoryPublishDeclineInput, MemoryPublishRequestInput
from server.memory.app import (
    disclosure,
    id_namespace,
    labels,
    publish_requests,
    set_commit,
    update,
)
from server.memory.store import publication_requests as store
from server.memory.store.pg_memory import ContendedBeforeCommitError
from server.observability import degradations
from server.operations import content
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal
from tests.unit.schema_ddl import column_names, columns

X = "x@acme.example"
ROW = "6f1c2a52-9d4e-4b8a-9c5e-1f2a3b4c5d6e"
SHA = "c" * 64
KEPT = ["t", f"user:{X}#kept"]
OPENED = datetime(2026, 3, 2, 9, 30)


def _request(rid: str, target: str, state: str = store.OPEN) -> store.Request:
    return store.Request(
        request_id=rid,
        namespace="t~derived",
        memory_id=ROW,
        label_set_id=7,
        content_sha256=SHA,
        target=target,
        requester=X,
        holders=("h@acme.example",),
        state=state,
        opened_at=OPENED,
    )


def _head(**more: Any) -> SimpleNamespace:
    fields = {
        "org": "acme",
        "namespace": "t~derived",
        "memory_id": ROW,
        "label_set_id": 7,
        "content_sha256": SHA.encode(),  # a FixedString read hands bytes
        "input_namespaces": KEPT,
        "reach_removed": [],
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "tags": [],
    }
    return SimpleNamespace(**{**fields, **more})


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The row's stored requests (`stored`), each close (`closed`: request id -> state) and
    each read of the row's requests (`reads`)."""
    state: dict[str, Any] = {"stored": [], "closed": [], "reads": 0}

    async def of_row(org: str, memory_id: str) -> list[store.Request]:
        state["reads"] += 1
        return list(state["stored"])

    async def close(org: str, states: Any) -> None:
        state["closed"].append(dict(states))

    monkeypatch.setattr(publish_requests.store, "of_row", of_row)
    monkeypatch.setattr(publish_requests, "_close", close)
    return state


def _row(**more: Any) -> dict[str, Any]:
    return {
        "namespace": "t~derived",
        "memory_id": ROW,
        "label_set_id": 7,
        "content_sha256": SHA,
        **more,
    }


# Fails when a pin of the same value withdraws the requests, or when a revision with other
# content or another label set leaves one open.
async def test_a_revision_withdraws_unless_it_changes_neither(requests: dict[str, Any]) -> None:
    requests["stored"] = [_request("r1", "t"), _request("r2", "u", store.DECLINED)]
    await publish_requests.withdraw_on_revision("acme", _head(), _row())
    assert requests["closed"] == [] and requests["reads"] == 0
    await publish_requests.withdraw_on_revision("acme", _head(), _row(content_sha256="d" * 64))
    await publish_requests.withdraw_on_revision("acme", _head(), _row(label_set_id=8))
    assert requests["closed"] == [{"r1": store.WITHDRAWN}] * 2


# Fails when a revision of a row that is not kept, or a copy under another memory id, reads
# the requests of a row.
async def test_only_a_kept_rows_own_next_version_reads_its_requests(
    requests: dict[str, Any],
) -> None:
    await publish_requests.withdraw_on_revision(
        "acme", _head(input_namespaces=["t", "kb"]), _row(label_set_id=8)
    )
    await publish_requests.withdraw_on_revision("acme", _head(), _row(memory_id="other"))
    await publish_requests.withdraw_on_revision("acme", None, _row())
    assert requests["reads"] == 0


# Fails when a disclosure's copy of the kept row withdraws the requests to its own target,
# which the disclosure publishes, or leaves the others open once it replaced the kept row
# where it is stored; or when a copy stored under the target's own name, which leaves the
# kept row as it was, withdraws any.
async def test_a_disclosures_copy_leaves_its_targets_requests_to_be_published(
    requests: dict[str, Any],
) -> None:
    requests["stored"] = [_request("r1", "t"), _request("r2", "u")]
    copy = _row(label_set_id=9)
    await publish_requests.withdraw_on_revision("acme", _head(), copy, published_to="t")
    assert requests["closed"] == [{"r2": store.WITHDRAWN}]
    requests["closed"].clear()
    await publish_requests.withdraw_on_revision(
        "acme", _head(), {**copy, "namespace": "t"}, published_to="t"
    )
    assert requests["closed"] == []
    # A disclosure that wrote other content than the requested version publishes none of it.
    await publish_requests.withdraw_on_revision(
        "acme", _head(), {**copy, "content_sha256": "d" * 64}, published_to="t"
    )
    assert requests["closed"] == [{"r1": store.WITHDRAWN, "r2": store.WITHDRAWN}]


# Fails when a kept row's tombstone leaves its open requests counted, closes them as anything
# but gone, reads the requests of a row that is not kept, or fails the removal when the
# close fails.
async def test_a_kept_rows_removal_closes_its_requests_as_gone(
    requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests["stored"] = [_request("r1", "t"), _request("r2", "u", store.DECLINED)]
    await publish_requests.close_on_removal(_head())
    assert requests["closed"] == [{"r1": store.GONE}]
    await publish_requests.close_on_removal(_head(input_namespaces=["t", "kb"]))
    assert requests["reads"] == 1

    async def down(org: str, memory_id: str) -> list[store.Request]:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(publish_requests.store, "of_row", down)
    await publish_requests.close_on_removal(_head())


# Fails when a bot acting for the person, or an agent's token, opens a request (or reads who
# would be asked), or when the refusal reads the row first.
async def test_only_the_persons_own_call_opens_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    async def own_kept_row(org: str, memory_id: str) -> Any:
        read.append(memory_id)
        return None

    monkeypatch.setattr(publish_requests, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(publish_requests, "current_auth", lambda: SimpleNamespace(subject=X))
    monkeypatch.setattr(publish_requests.reviewers, "own_call", lambda: False)
    for dry_run in (False, True):
        sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t", dry_run=dry_run)
        with pytest.raises(AuthInsufficientError) as refused:
            await publish_requests.handle_publish_request(sent)
        assert refused.value.extra["reason"] == "person_only"
    assert read == []
    monkeypatch.setattr(publish_requests.reviewers, "own_call", lambda: True)
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    assert not (await publish_requests.handle_publish_request(sent)).found
    assert read == [ROW]


# Fails when a bot acting for a holder, or an agent's token, declines a request, or when the
# refusal reads the requests naming the caller first.
async def test_only_the_holders_own_call_declines(
    monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]
) -> None:
    read: list[str] = []

    async def named_requests(org: str) -> tuple[OpenRequest, ...]:
        read.append(org)
        return (_open("r1", "t"),)

    async def by_id(org: str, request_id: str) -> store.Request:
        return _request(request_id, "t")

    monkeypatch.setattr(publish_requests, "named_requests", named_requests)
    monkeypatch.setattr(publish_requests.store, "by_id", by_id)
    monkeypatch.setattr(publish_requests, "current_auth", lambda: SimpleNamespace(subject=X))
    monkeypatch.setattr(publish_requests.reviewers, "own_call", lambda: False)
    sent = MemoryPublishDeclineInput(org="acme", request_id="r1")
    with pytest.raises(AuthInsufficientError) as refused:
        await publish_requests.handle_publish_decline(sent)
    assert refused.value.extra["reason"] == "person_only"
    assert read == [] and requests["closed"] == []
    monkeypatch.setattr(publish_requests.reviewers, "own_call", lambda: True)
    assert (await publish_requests.handle_publish_decline(sent)).declined
    assert read == ["acme"] and requests["closed"] == [{"r1": store.DECLINED}]


# Fails when a request naming the caller is declined though the caller holds no writer on its
# target: when `requested` admits a request its check refuses, when the server installs
# another check than `still_holds`, or when `still_holds` does not ask for writer there.
async def test_a_holder_without_writer_on_the_target_declines_nothing(
    monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]
) -> None:
    asked: list[tuple[str, Role]] = []

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        asked.append((namespace, role))
        return False

    async def open_requests_for(org: str, subject: str) -> list[OpenRequest]:
        return [_open("r1", "t")]

    async def by_id(org: str, request_id: str) -> store.Request:
        return _request(request_id, "t")

    monkeypatch.setattr(disclosure.authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(namespace_labels, "open_requests_for", open_requests_for)
    # As the suite's conftest installed it, through the `wire()` every server start calls.
    assert namespace_labels._request_check is publish_requests.still_holds
    monkeypatch.setattr(publish_requests.store, "by_id", by_id)
    monkeypatch.setattr(publish_requests, "_own_call", lambda: True)
    sent = MemoryPublishDeclineInput(org="acme", request_id="r1")
    with acting_as(principal(Role.WRITER, org="acme", subject=X, service_account=False)):
        assert not (await publish_requests.handle_publish_decline(sent)).declined
    assert asked == [("t", Role.WRITER)] and requests["closed"] == []


# Fails when a decline of a request its store cannot read is answered as for a missing one,
# which the requests naming the caller, read as none while their store does not answer, would
# make of it; when a request that names someone else, is closed or is not stored is closed;
# or when a decline of one of those skips the read of the requests naming the caller.
async def test_a_decline_reads_its_request_before_the_requests_naming_the_caller(
    monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]
) -> None:
    now: dict[str, Any] = {"named": (), "stored": ConnectionError("store unreachable")}
    reads: list[str] = []

    async def named_requests(org: str) -> tuple[OpenRequest, ...]:
        reads.append("named")
        return now["named"]

    async def by_id(org: str, request_id: str) -> store.Request | None:
        reads.append("stored")
        if isinstance(now["stored"], Exception):
            raise now["stored"]
        return now["stored"]

    monkeypatch.setattr(publish_requests, "named_requests", named_requests)
    monkeypatch.setattr(publish_requests.store, "by_id", by_id)
    monkeypatch.setattr(publish_requests, "_own_call", lambda: True)
    sent = MemoryPublishDeclineInput(org="acme", request_id="r1")
    with pytest.raises(ConnectionError):
        await publish_requests.handle_publish_decline(sent)
    assert reads == ["stored"]
    now["stored"] = _request("r1", "t")
    assert not (await publish_requests.handle_publish_decline(sent)).declined
    now["named"] = (_open("r1", "t"),)
    for stored in (_request("r1", "t", store.DECLINED), None):
        now["stored"] = stored
        assert not (await publish_requests.handle_publish_decline(sent)).declined
    assert reads == ["stored"] + ["stored", "named"] * 3
    assert requests["closed"] == []


@pytest.fixture
def opening(monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]) -> dict[str, Any]:
    """The person's own kept row in `t`'s shadow, one holder, and the fleet's state
    (`fleet`), with each insert recorded (`inserted`)."""
    state: dict[str, Any] = {"fleet": False, "inserted": []}
    row = SimpleNamespace(**{**vars(_head()), "memory_id": ROW})

    async def own_kept_row(org: str, memory_id: str) -> Any:
        return row

    async def items_of_set(org: str, namespace: str, label_set_id: int) -> Any:
        return 3, ()

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> tuple[str, ...]:
        return ("h@acme.example",)

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == publish_requests.PUBLICATION_REQUESTS_MIGRATION
        return bool(state["fleet"])

    async def insert(org: str, request: store.Request) -> None:
        state["inserted"].append(request)

    async def changed(org: str, *, kind: str) -> None:
        return None

    monkeypatch.setattr(publish_requests, "_own_call", lambda: True)
    monkeypatch.setattr(publish_requests, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(publish_requests.labels, "items_of_set", items_of_set)
    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    monkeypatch.setattr(publish_requests.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(publish_requests.store, "insert", insert)
    monkeypatch.setattr(publish_requests.grant_cache, "changed", changed)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    return state


# Fails when a request opens while a replica that does not withdraw requests on a revision
# still serves, when a dry run waits for the fleet, or when the request stores no content
# hash of the version it names.
async def test_a_request_opens_once_every_replica_withdraws_on_a_revision(
    opening: dict[str, Any],
) -> None:
    dry = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t", dry_run=True)
    assert (await publish_requests.handle_publish_request(dry)).holders == ["h@acme.example"]
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    with pytest.raises(OverloadedError) as refused:
        await publish_requests.handle_publish_request(sent)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert opening["inserted"] == []
    opening["fleet"] = True
    out = await publish_requests.handle_publish_request(sent)
    (opened,) = opening["inserted"]
    assert out.requested and (opened.label_set_id, opened.content_sha256) == (7, SHA)


# Fails when a request opens, or its dry run answers, on the person's kept decision, or kept
# row tagged a decision, whose copy would be stored apart, before the row's requests are
# read, or is refused in words that do not say no request was opened: every holder's
# disclosure of it is refused. One whose label names only its person, copied into the
# target, is asked as any row.
@pytest.mark.parametrize(
    ("memory_type", "tags"), [("decision", []), ("semantic", ["decision"])], ids=["kind", "tagged"]
)
async def test_a_request_on_a_kind_row_stored_apart_is_refused(
    opening: dict[str, Any],
    requests: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
    tags: list[str],
) -> None:
    opening["fleet"] = True
    held = {"row": _head(memory_type=memory_type, tags=tags)}

    async def own_kept_row(org: str, memory_id: str) -> Any:
        return held["row"]

    monkeypatch.setattr(publish_requests, "_own_kept_row", own_kept_row)
    for dry_run in (True, False):
        sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t", dry_run=dry_run)
        with pytest.raises(LabelTooWideError) as refused:
            await publish_requests.handle_publish_request(sent)
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["t"])
        # The request's own words: no request was opened.
        assert refused.value.message == publish_requests.labels.KIND_ROW_STORED + (
            " Published, this row would be stored under its label, which names namespaces not "
            "every reader of the target reads: t. No request was opened. Save the text with "
            "memory.set under a type of no kind and without the `decision` tag to publish it."
        )
    assert opening["inserted"] == [] and requests["reads"] == 0
    held["row"] = _head(memory_type=memory_type, tags=tags, input_namespaces=[f"user:{X}#kept"])
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    assert (await publish_requests.handle_publish_request(sent)).requested
    (opened,) = opening["inserted"]
    assert (opened.memory_id, opened.target) == (ROW, "t")


# Fails when an open request on the same label set but another content is kept in place of
# a new one: it names a version the holders were not asked about.
async def test_an_open_request_on_other_content_is_withdrawn_by_a_new_one(
    opening: dict[str, Any], requests: dict[str, Any]
) -> None:
    opening["fleet"] = True
    stale = replace(_request("r1", "t"), content_sha256="d" * 64)
    requests["stored"] = [stale]
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    assert (await publish_requests.handle_publish_request(sent)).requested
    assert requests["closed"] == [{"r1": store.WITHDRAWN}]
    requests["stored"], requests["closed"] = [_request("r2", "t")], []
    out = await publish_requests.handle_publish_request(sent)
    assert not out.requested and out.request is not None and out.request.request_id == "r2"
    assert requests["closed"] == []


# Fails when a call on the version an open request names, made when other people could
# publish it than those the request names, answers that request, which may name no one who
# can act on it; or when the same people in another spelling open a new one.
async def test_an_open_request_asked_of_other_people_is_opened_anew(
    opening: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    opening["fleet"] = True
    now = {"holders": ("H@acme.example",)}

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> tuple[str, ...]:
        return now["holders"]

    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    requests["stored"] = [_request("r1", "t")]
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    assert not (await publish_requests.handle_publish_request(sent)).requested
    assert requests["closed"] == [] and opening["inserted"] == []
    now["holders"] = ("g@acme.example",)
    assert (await publish_requests.handle_publish_request(sent)).requested
    assert requests["closed"] == [{"r1": store.WITHDRAWN}]
    (opened,) = opening["inserted"]
    assert opened.holders == ("g@acme.example",) and opened.request_id != "r1"


# Fails when the person's dry run answers as open a request on a version the row moved on
# from by a path that closed none (a rollback, a withdrawal that failed), which no holder can
# act on and which the drawer would show waiting with no way to ask again; when a dry run, or
# a call refused for the fleet or no_publisher, stores its close; or when a call answers one
# on the row's version as withdrawn.
async def test_a_request_the_row_moved_on_from_is_answered_withdrawn_and_closed_by_the_next(
    opening: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = {"holders": ("h@acme.example",)}

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> tuple[str, ...]:
        return now["holders"]

    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    requests["stored"] = [replace(_request("r1", "t"), content_sha256="d" * 64)]
    for target in ("t", None):
        dry = MemoryPublishRequestInput(org="acme", memory_id=ROW, target=target, dry_run=True)
        out = await publish_requests.handle_publish_request(dry)
        assert out.request is not None and out.request.state == "withdrawn"
        assert out.request.closed_at is not None
    # Without a target, no request is open: who could publish it is not read.
    assert out.holders == []
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    with pytest.raises(OverloadedError):
        await publish_requests.handle_publish_request(sent)
    opening["fleet"], now["holders"] = True, ()
    with pytest.raises(PreconditionFailedError) as refused:
        await publish_requests.handle_publish_request(sent)
    assert refused.value.extra["reason"] == "no_publisher"
    assert requests["closed"] == [] and opening["inserted"] == []
    now["holders"] = ("h@acme.example",)
    assert (await publish_requests.handle_publish_request(sent)).requested
    assert requests["closed"] == [{"r1": store.WITHDRAWN}]
    (opened,) = opening["inserted"]
    assert opened.request_id != "r1" and opened.content_sha256 == SHA
    requests["stored"], requests["closed"] = [_request("r2", "t")], []
    dry = MemoryPublishRequestInput(org="acme", memory_id=ROW, dry_run=True)
    out = await publish_requests.handle_publish_request(dry)
    assert out.request is not None and out.request.state == "open"
    assert requests["closed"] == []


# Fails when the drawer's dry run of a row kept in a personal collection, which names no
# target, does not name who could publish the row to its open request's target, which the
# drawer compares with the people the request names; when it reads them with no request
# open; or when it is refused no_publisher, which only a call naming a target is.
async def test_a_dry_run_without_a_target_names_the_open_requests_holders(
    opening: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    now = {"holders": ("g@acme.example",)}

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> tuple[str, ...]:
        asked.append(target)
        return now["holders"]

    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    requests["stored"] = [_request("r1", "u")]
    dry = MemoryPublishRequestInput(org="acme", memory_id=ROW, dry_run=True)
    out = await publish_requests.handle_publish_request(dry)
    assert out.holders == ["g@acme.example"] and out.request is not None
    assert (out.request.target, asked) == ("u", ["u"])
    now["holders"] = ()
    assert (await publish_requests.handle_publish_request(dry)).holders == []
    requests["stored"] = [_request("r1", "u", store.DECLINED)]
    out = await publish_requests.handle_publish_request(dry)
    assert out.holders == [] and out.request is not None and out.request.state == "declined"
    assert asked == ["u", "u"]


# Fails when two calls that read the same last request of a row and target store two
# requests, which a decline would then close only one of, or when a request asked again
# after its last one closed, or to another target, reuses that one's id.
async def test_calls_that_read_the_same_last_request_open_the_same_one(
    opening: dict[str, Any], requests: dict[str, Any]
) -> None:
    opening["fleet"] = True
    sent = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="t")
    await publish_requests.handle_publish_request(sent)
    await publish_requests.handle_publish_request(sent)
    first, again = opening["inserted"]
    assert first.request_id == again.request_id
    requests["stored"] = [replace(first, state=store.DECLINED)]
    await publish_requests.handle_publish_request(sent)
    elsewhere = MemoryPublishRequestInput(org="acme", memory_id=ROW, target="u")
    await publish_requests.handle_publish_request(elsewhere)
    ids = [r.request_id for r in opening["inserted"]]
    assert len(set(ids)) == 3


# Fails when a ClickHouse close stores a closed request again under another state (a decline
# overwritten by a withdrawal), stores a request without reading its current state first,
# closes several requests in more than one read and one insert, or stores an open request at
# a version a close could fall below: a second call that read the same last request stores
# the same open request, which may land after a holder declined it.
async def test_a_clickhouse_close_stores_only_the_requests_read_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = [_request("r1", "t"), _request("r2", "u", store.DECLINED), _request("r3", "v")]
    sent: dict[str, Any] = {"read": [], "inserted": []}

    class Client:
        async def query_all(self, sql: str, params: Any, **kw: Any) -> list[dict[str, Any]]:
            sent["read"].append(sorted(params["rids"]))
            return [asdict(r) for r in current]

        async def insert(self, table: str, rows: Any, **kw: Any) -> None:
            sent["inserted"].append(rows)

    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", Client)
    at = datetime(2026, 3, 3, 8, 0)
    closes = {"r1": store.WITHDRAWN, "r2": store.WITHDRAWN, "r3": store.GONE}
    await store.close("acme", closes, at)
    assert sent["read"] == [["r1", "r2", "r3"]]
    (rows,) = sent["inserted"]
    assert [(r["request_id"], r["state"], r["closed_at"]) for r in rows] == [
        ("r1", store.WITHDRAWN, at),
        ("r3", store.GONE, at),
    ]
    # A close takes the table's default version, its insert time; an open request the lowest.
    assert not any("version" in r for r in rows)
    sent["inserted"].clear()
    await store.insert("acme", _request("r4", "t"))
    assert [r["version"] for r in sent["inserted"][0]] == [1]


# Fails when a request is stored without a column of loom.publication_requests: under FINAL
# the new version would serve that column's DEFAULT in place of the value the request held.
# An open request is stored with every column; a close stores the request again as its read
# holds it, with every column but the `version` the table stamps, and that read selects each
# of them but the org it is keyed by.
async def test_a_stored_request_carries_every_column_of_its_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _request("r1", "t")
    recorded = RecordingCH().on(f"FROM {store.TABLE} FINAL", [asdict(opened)])
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    recorded.install(monkeypatch)
    await store.insert("acme", opened)
    await store.close("acme", {"r1": store.DECLINED}, datetime(2026, 3, 3, 8, 0))
    first, closed = recorded.inserted(store.TABLE)
    schema = set(column_names("publication_requests", materialized=False))
    assert (set(first), first["state"]) == (schema, store.OPEN)
    assert (set(closed), closed["state"]) == (schema - {"version"}, store.DECLINED)
    [read] = recorded.statements(f"FROM {store.TABLE} FINAL")
    assert f"SELECT {store._COLUMNS}\n" in read.sql
    selected = {c.rsplit(" AS ", 1)[-1].strip() for c in store._COLUMNS.split(",")}
    assert selected == schema - {"org", "version"}
    assert columns("publication_requests")["version"] == (
        "UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))"
    )


# Fails when a close that follows a publication or a revision that landed fails the call,
# which the publication or the revision has already answered for.
async def test_a_close_after_what_it_follows_landed_is_logged_and_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(org: str, memory_id: str) -> list[store.Request]:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(publish_requests.store, "of_row", down)
    await publish_requests.close_on_disclosure("acme", ROW, "t")
    await publish_requests.withdraw_on_revision("acme", _head(), _row(label_set_id=8))


# Fails when a revision by id withdraws its row's requests before it lands, or when one
# refused before it lands withdraws them.
async def test_a_revision_by_id_withdraws_once_it_lands(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def land(*args: Any, **kw: Any) -> None:
        order.append("landed")

    async def withdraw(org: str, head: Any, row: Any, **kw: Any) -> None:
        order.append("withdrawn")

    async def record() -> None:
        return None

    def revise() -> Any:
        return update._land_revision(
            _head(),
            {"org": "acme"},
            [],
            None,
            None,
            searchable=True,
            high=False,
            record=record,
            op="memory.update_by_id",
            own=True,
        )

    monkeypatch.setattr(update.pg, "enabled", lambda: False)
    monkeypatch.setattr(update, "_land_inserted", land)
    monkeypatch.setattr(publish_requests, "withdraw_on_revision", withdraw)
    assert await revise() is None
    assert order == ["landed", "withdrawn"]

    async def moved(*args: Any, **kw: Any) -> None:
        raise ContendedBeforeCommitError("the head moved")

    monkeypatch.setattr(update, "_land_inserted", moved)
    with pytest.raises(ContendedBeforeCommitError):
        await revise()
    assert order == ["landed", "withdrawn"]


# Fails when a memory.set withdraws its key's requests before its row is stored, or when a
# disclosure's copy does not leave its target's requests for the disclosure to publish.
async def test_a_set_withdraws_once_its_row_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def withdraw(org: str, head: Any, row: Any, *, published_to: str = "") -> None:
        seen.append(published_to)

    async def step() -> int:
        return 1

    monkeypatch.setattr(publish_requests, "withdraw_on_revision", withdraw)
    sent = SimpleNamespace(org="acme", namespace="t", _disclosed=None)
    w: Any = SimpleNamespace(
        inserted=False, pending=None, existing=_head(), memory_row=_row(), input=sent
    )
    assert await set_commit.finished(w, step()) == 1
    assert seen == []
    w.inserted = True
    await set_commit.finished(w, step())
    sent._disclosed = ()
    await set_commit.finished(w, step())
    assert seen == ["", "t"]


def _open(rid: str, target: str, shadow: str = "t~derived", mid: str = ROW) -> OpenRequest:
    return OpenRequest(rid, shadow, mid, 7, SHA, target, X, OPENED)


OTHER = "7a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d"
GONE = "8b3c4d5e-6f7a-4b2c-9d3e-4f5a6b7c8d9e"
LAG = "9c4d5e6f-7a8b-4c3d-8e4f-5a6b7c8d9e0f"


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    found: dict[str, Any],
    strong: dict[str, Any] | None = None,
    copies: dict[str, Any] | None = None,
) -> dict[str, list[Any]]:
    """The live heads `found` of the shadows by memory id, each admitted by the caller's
    label scope, those a sequentially consistent read finds (`strong`, else `found`), and
    the live heads `copies` that carry an id in a target; the plain reads of the heads
    (`reads`) and the sequentially consistent ones (`strong`), (namespace, ids) each, the
    targets of each scope built (`scopes`) and each close (`closed`: request id -> state)."""
    seen: dict[str, list[Any]] = {"reads": [], "strong": [], "closed": [], "scopes": []}
    latest = found if strong is None else strong

    async def heads(org: str, namespace: str, ids: Any, *, strong: bool = False) -> Any:
        seen["strong" if strong else "reads"].append((namespace, list(ids)))
        now = (latest if strong else found) if naming.is_shadow(namespace) else copies or {}
        return {m: now[m] for m in ids if m in now}

    async def scope(org: str, targets: Any) -> LabelScope:
        if targets is None:
            # The org-wide scope an id's holder lookup reads the heads under.
            return LabelScope(targets=None)
        seen["scopes"].append(list(targets))
        return LabelScope(targets=tuple(targets))

    async def close(org: str, states: Any) -> None:
        seen["closed"].append(dict(states))

    monkeypatch.setattr(publish_requests.memory_repo, "heads_by_ids_for_write", heads)
    monkeypatch.setattr(publish_requests.label_scope, "scope", scope)
    monkeypatch.setattr(publish_requests.label_scope, "admits", lambda row, label, **kw: True)
    monkeypatch.setattr(publish_requests, "_close", close)
    return seen


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> dict[str, Requested]:
    """The requests naming the caller (`requests`), as `namespace_labels.requested` reads
    them."""
    state = {"requests": Requested()}

    async def requested(org: str) -> Requested:
        return state["requests"]

    monkeypatch.setattr(publish_requests.namespace_labels, "requested", requested)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    return state


# Fails when the worklist says a namespace's list is whole while the read of every request
# naming the caller was cut at its cap, or cut when it was not.
async def test_the_worklist_cap_is_the_cap_of_every_request_naming_the_caller(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Requested]
) -> None:
    _serve(monkeypatch, {ROW: _head()})
    named["requests"] = Requested((_open("r1", "t"), _open("r2", "u")), capped=True)
    n, capped, entries = await publish_requests.requested_waiting("acme", "t", 10, None)
    assert (n, capped, [e.ref for e in entries]) == (1, True, ["r1"])
    named["requests"] = Requested((_open("r1", "t"),), capped=False)
    assert (await publish_requests.requested_waiting("acme", "t", 10, None))[1] is False


# Fails when the worklist lists a request whose row's live head is another version, or has
# none, which the Requests view leaves out and so offers no decline of, or reads the heads
# once per request.
async def test_the_worklist_lists_a_request_while_its_version_is_served(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Requested]
) -> None:
    # The second row's head is another version under the same label set; the third is gone.
    revised = _head(memory_id=OTHER, content_sha256="d" * 64)
    seen = _serve(monkeypatch, {ROW: _head(), OTHER: revised})
    named["requests"] = Requested(
        (_open("r1", "t"), _open("r2", "t", mid=OTHER), _open("r3", "t", mid=GONE))
    )
    n, _, entries = await publish_requests.requested_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries]) == (1, ["r1"])
    assert seen["reads"] == [("t~derived", [ROW, OTHER, GONE])]


# Fails when a list leaves open a request whose row moved on, which whoami and the Review
# queue badge would count for holders who can act on no version of it; when it closes, or
# leaves out, one whose row only a plain read shows at another version; when it reads the
# served rows again; when it closes them in more than one close, each a store write and a
# move of the requests' watermark; or when a failed read or close fails the list.
async def test_a_list_closes_the_requests_whose_row_moved_on(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Requested]
) -> None:
    revised = _head(memory_id=OTHER, content_sha256="d" * 64)
    # A plain read lags the version `LAG`'s request was opened on.
    plain = {ROW: _head(), OTHER: revised, LAG: _head(memory_id=LAG, content_sha256="e" * 64)}
    seen = _serve(monkeypatch, plain, strong={**plain, LAG: _head(memory_id=LAG)})
    named["requests"] = Requested(
        (
            _open("r1", "t"),
            _open("r2", "t", mid=OTHER),
            _open("r3", "t", mid=GONE),
            _open("r4", "t", mid=LAG),
        )
    )
    n, _, entries = await publish_requests.requested_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries]) == (2, ["r1", "r4"])
    assert seen["strong"] == [("t~derived", [OTHER, GONE, LAG])]
    assert seen["closed"] == [{"r2": store.WITHDRAWN, "r3": store.GONE}]

    async def down(org: str, states: Any) -> None:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(publish_requests, "_close", down)
    assert (await publish_requests.requested_waiting("acme", "t", 10, None))[0] == 2
    plain_heads = publish_requests.memory_repo.heads_by_ids_for_write

    async def unread(org: str, namespace: str, ids: Any, *, strong: bool = False) -> Any:
        if strong:
            raise ConnectionError("replica unreachable")
        return await plain_heads(org, namespace, ids)

    # With no sequentially consistent read, only the requests the plain read shows current.
    monkeypatch.setattr(publish_requests.memory_repo, "heads_by_ids_for_write", unread)
    assert (await publish_requests.requested_waiting("acme", "t", 10, None))[0] == 1


# Fails when a list whose sequentially consistent read fails leaves out a request a lagging
# plain read showed moved on with nothing in `degraded`, so a holder reads a list smaller
# than it says; or when a close that fails after that read answered notes one.
async def test_a_list_says_so_when_the_read_that_confirms_a_moved_on_request_fails(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Requested]
) -> None:
    # A plain read lags the version `LAG`'s request was opened on.
    plain = {
        ROW: _head(memory_key="k"),
        LAG: _head(memory_key="lag", memory_id=LAG, content_sha256="e" * 64),
    }
    _serve(monkeypatch, plain, strong={**plain, LAG: _head(memory_key="lag", memory_id=LAG)})
    named["requests"] = Requested((_open("r1", "t"), _open("r4", "t", mid=LAG)))

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        return {pair: (3, ()) for pair in wanted}

    async def down(org: str, states: Any) -> None:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(publish_requests.labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(publish_requests, "_close", down)
    with degradations.scoped():
        _, _, entries = await publish_requests.requested_waiting("acme", "t", 10, None)
        assert [e.ref for e in entries] == ["r1", "r4"]
        assert degradations.current() == []
    plain_heads = publish_requests.memory_repo.heads_by_ids_for_write

    async def unread(org: str, namespace: str, ids: Any, *, strong: bool = False) -> Any:
        if strong:
            raise ConnectionError("replica unreachable")
        return await plain_heads(org, namespace, ids)

    monkeypatch.setattr(publish_requests.memory_repo, "heads_by_ids_for_write", unread)
    note = "publication_requests: moved_on_unconfirmed (ConnectionError)"
    with degradations.scoped():
        _, _, entries = await publish_requests.requested_waiting("acme", "t", 10, None)
        assert [e.ref for e in entries] == ["r1"]
        assert degradations.current() == [note]
    with degradations.scoped():
        assert [r.request_id for r in await publish_requests.requests_view("acme")] == ["r1"]
        assert degradations.current() == [note]


# Fails when the worklist lists a declined request whose row has no live head in its shadow,
# which no new request can settle, reads the heads once per request, or reads the target's
# heads for a row that has no head kept for the caller.
async def test_a_declined_request_of_a_removed_row_leaves_the_worklist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    declined = [
        replace(_request("r1", "t", store.DECLINED), closed_at=OPENED),
        replace(_request("r2", "t", store.DECLINED), memory_id=GONE, closed_at=OPENED),
        replace(_request("r3", "u", store.DECLINED), namespace="u~derived", closed_at=OPENED),
    ]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        assert list(spellings) == [X]
        return declined

    seen = _serve(monkeypatch, {ROW: _head()})
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    n, capped, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, capped, [e.ref for e in entries]) == (1, False, ["r1"])
    assert seen["reads"] == [("t~derived", [ROW, GONE]), ("t", [ROW])] and seen["closed"] == []


# Fails when the worklist lists a declined request whose row's live head in its shadow is not
# kept for the caller: a share, or a disclosure's copy stored there, is the row's next version
# under its id without the kept entry, and a head kept for a writer identity or for another
# person is no row of the caller's. memory.publish_request answers each as a missing row.
async def test_a_declined_request_of_a_row_that_is_not_kept_leaves_the_worklist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bots, theirs = (f"00000000-0000-4000-8000-{n:012d}" for n in (1, 2))
    declined = [
        replace(_request("r1", "t", store.DECLINED), closed_at=OPENED),
        replace(_request("r2", "t", store.DECLINED), memory_id=OTHER, closed_at=OPENED),
        replace(_request("r3", "t", store.DECLINED), memory_id=bots, closed_at=OPENED),
        replace(_request("r4", "t", store.DECLINED), memory_id=theirs, closed_at=OPENED),
    ]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    # `OTHER`'s head is the row as its share stores it: its label without the kept entry.
    # `bots`' head is kept for a writer identity and `theirs`' for another person.
    heads = {
        ROW: _head(),
        OTHER: _head(memory_id=OTHER, input_namespaces=["t"]),
        bots: _head(memory_id=bots, input_namespaces=["t", "user:bot:sa:helper#kept"]),
        theirs: _head(memory_id=theirs, input_namespaces=["t", "user:y@acme.example#kept"]),
    }
    _serve(monkeypatch, heads)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries]) == (1, ["r1"])


# Fails when the worklist lists a declined request on a kept decision, or a kept row tagged a
# decision, whose disclosure would store it apart: memory.publish_request refuses every new
# request on it, so none can settle it, and the drawer shows it no more. One whose label names
# only its person is listed, and the target's heads are read for the listed rows alone.
async def test_a_declined_request_on_a_kind_row_stored_apart_leaves_the_worklist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kind, tagged, alone = (f"00000000-0000-4000-8000-{n:012d}" for n in (3, 4, 5))
    declined = [
        replace(_request("r1", "t", store.DECLINED), closed_at=OPENED),
        replace(_request("r2", "t", store.DECLINED), memory_id=kind, closed_at=OPENED),
        replace(_request("r3", "t", store.DECLINED), memory_id=tagged, closed_at=OPENED),
        replace(_request("r4", "t", store.DECLINED), memory_id=alone, closed_at=OPENED),
    ]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    heads = {
        ROW: _head(),
        kind: _head(memory_id=kind, memory_type="decision"),
        tagged: _head(memory_id=tagged, tags=["decision"]),
        alone: _head(memory_id=alone, memory_type="decision", input_namespaces=[f"user:{X}#kept"]),
    }
    seen = _serve(monkeypatch, heads)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries]) == (2, ["r1", "r4"])
    assert seen["reads"] == [("t~derived", [ROW, kind, tagged, alone]), ("t", [ROW, alone])]


# Fails when the worklist builds the namespace's label scope, or reads the target's heads, for
# a page none of whose rows has a live head kept for the caller: the shadow's heads alone
# settle a row whose head is a share's, one kept for another person, and one that is removed.
async def test_a_page_with_no_head_kept_for_the_caller_builds_no_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [ROW, OTHER, GONE]
    declined = [
        replace(_request(f"r{n}", "u", store.DECLINED), memory_id=mid, closed_at=OPENED)
        for n, mid in enumerate(ids, 1)
    ]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    heads = {
        ROW: _head(input_namespaces=["t"]),
        OTHER: _head(memory_id=OTHER, input_namespaces=["t", "user:y@acme.example#kept"]),
    }
    seen = _serve(monkeypatch, heads)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    assert await publish_requests.declined_waiting("acme", "t", 10, None) == (0, False, [])
    assert (seen["reads"], seen["scopes"]) == ([("t~derived", ids)], [])


# Fails when the worklist's `capped` is counted over the requests of the namespace asked
# for, or over those it lists, in place of the read: a read cut at `DECLINED_READ_MAX` may
# have left out requests of that namespace, so the count is a floor even when it lists none.
# A read one short of the cap read every request. A read at its cap that holds one request
# the worklist lists and one of a row with a newer copy in its target counts the first alone.
async def test_a_declined_read_at_its_cap_says_so_whatever_it_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elsewhere = [
        replace(_request(f"r{n}", "t", store.DECLINED), namespace="u~derived", closed_at=OPENED)
        for n in range(publish_requests.DECLINED_READ_MAX)
    ]
    here = [
        replace(_request("k1", "u", store.DECLINED), closed_at=OPENED),
        replace(_request("k2", "u", store.DECLINED), memory_id=OTHER, closed_at=OPENED),
    ]
    now = {"declined": elsewhere}

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        assert limit == publish_requests.DECLINED_READ_MAX
        return now["declined"]

    kept = {ROW: _head(version=3), OTHER: _head(memory_id=OTHER, version=3)}
    _serve(monkeypatch, kept, copies={OTHER: _head(memory_id=OTHER, namespace="t", version=4)})
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    assert await publish_requests.declined_waiting("acme", "t", 10, None) == (0, True, [])
    now["declined"] = elsewhere[1:]
    assert await publish_requests.declined_waiting("acme", "t", 10, None) == (0, False, [])
    now["declined"] = [*here, *elsewhere[2:]]
    n, capped, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, capped, [e.ref for e in entries]) == (1, True, ["k1"])


# Fails when the worklist lists a declined request whose row memory.publish_request does not
# find, or leaves out one it finds. The op reads by id, which answers the newest row of the
# id under the target and its shadow that the caller's label scope admits. After the person's
# own disclosure of a kept row whose label names no namespace that is the copy stored in the
# target under the row's id, so no request can name the kept row beside it; a kept head
# written after such a copy is the newest row, which a request finds, as is one beside a
# copy the caller's label scope leaves out; and a kept head that scope leaves out is read by
# no call of the caller's. A copy at the kept head's own version takes the request off too:
# the read by id gives a tie in version to the target's row, as the read that serves such
# heads does (`served_heads_by_ids`). Fails too when the heads are read once per request,
# when the target's heads are read for a row the scope leaves out, or when the namespace's
# scope is built once per request.
async def test_a_declined_request_is_listed_only_where_a_request_finds_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copied, rewritten, hidden, sealed, tied = (
        f"00000000-0000-4000-8000-{n:012d}" for n in range(1, 6)
    )
    ids = [ROW, copied, rewritten, hidden, sealed, tied]
    declined = [
        replace(_request(f"r{n}", "u", store.DECLINED), memory_id=mid, closed_at=OPENED)
        for n, mid in enumerate(ids, 1)
    ]
    # Each row's kept head in `t`'s shadow, and the head four of the ids have in `t` itself:
    # a copy newer than the kept head of `copied` and of `sealed`, older than that of
    # `rewritten`, and at the version of that of `tied`. The caller's label scope leaves out
    # `hidden`'s kept head and `sealed`'s copy.
    kept = {mid: _head(memory_id=mid, version=5 if mid == rewritten else 3) for mid in ids}
    plain = {"namespace": "t", "label_set_id": 0, "input_namespaces": []}
    copies = {
        mid: _head(memory_id=mid, version=3 if mid == tied else 4, **plain)
        for mid in (copied, rewritten, sealed, tied)
    }

    def admitted(row: Any, label: Any = None, **kw: Any) -> bool:
        return (row.memory_id, row.namespace) not in {(hidden, "t~derived"), (sealed, "t")}

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        # The target's row first: of two rows at one version `max` answers the first.
        rows = [r for r in (copies.get(memory_id), kept.get(memory_id)) if r and admitted(r)]
        return max(rows, key=lambda r: r.version, default=None)

    async def namespace_for_id(org: str, memory_id: str, role: Role, *, strong: bool) -> str:
        return "t"

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    seen = _serve(monkeypatch, kept, copies=copies)
    monkeypatch.setattr(publish_requests.label_scope, "admits", admitted)
    monkeypatch.setattr(publish_requests.memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(publish_requests, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    n, capped, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, capped, [e.ref for e in entries]) == (3, False, ["r1", "r3", "r5"])
    found = [mid for mid in ids if await publish_requests._own_kept_row("acme", mid) is not None]
    assert found == [ROW, rewritten, sealed]
    assert seen["reads"] == [("t~derived", ids), ("t", [ROW, copied, rewritten, sealed, tied])]
    assert seen["scopes"] == [["t"]]


# Fails when the worklist lists, to a call that is served no per-item row, a declined
# request whose kept head's label set carries items, or, to a call that is served its own
# alone, one whose such head another actor wrote: `label_scope.admits` itself judges each
# kept head here. A kept write stores its items in the row's label set. Under the scope
# the loader builds for the call (`as_loaded`; tests/unit/test_namespace_labels_items.py
# holds what it builds) no row is read under that set for a call that serves no per-item
# row, the rows the call's writer wrote for a call that serves its own
# (`LabelScope.own_only`), and every row for a call with the field absent or true. Under a
# scope built for every row (`whole`) `admits` leaves the same heads out by the rows the
# call serves. Fails too when the target's heads are read for a kept head the call is not
# served.
@pytest.mark.parametrize(
    ("sent", "serves", "listed"),
    [
        (False, (Items.NONE, Rows.NONE), []),
        ("own", (Items.NONE, Rows.OWN), ["r1"]),
        (None, (Items.ADMITTED, Rows.ADMITTED), ["r1", "r2"]),
        (True, (Items.ADMITTED, Rows.ADMITTED), ["r1", "r2"]),
    ],
)
async def test_a_declined_request_is_listed_where_the_calls_per_item_rows_hold_its_kept_head(
    monkeypatch: pytest.MonkeyPatch, sent: Any, serves: tuple[Items, Rows], listed: list[str]
) -> None:
    writer, shadow = f"human:{X}", "t~derived"
    declined = [
        replace(_request("r1", "u", store.DECLINED), closed_at=OPENED),
        replace(_request("r2", "u", store.DECLINED), memory_id=OTHER, closed_at=OPENED),
    ]
    # Two kept heads of one label set: the call's writer wrote the first, another the second.
    heads = {
        ROW: _head(actor=writer, version=3),
        OTHER: _head(memory_id=OTHER, actor="process:sa:other", version=3),
    }
    held = {shadow: frozenset({7})}
    whole = LabelScope(targets=("t",), shadows={shadow: (7,)}, per_item=held, own_actor=writer)
    as_loaded = {
        Rows.NONE: LabelScope(targets=("t",)),
        Rows.OWN: LabelScope(targets=("t",), own_only=held, own_actor=writer),
        Rows.ADMITTED: whole,
    }
    built = {"scope": whole}

    async def scope(org: str, targets: Any) -> LabelScope:
        return built["scope"]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    facts = per_item_scope.RequestFacts(op="namespace.worklist", transport="http", own_actor=writer)
    call = per_item_scope.resolve(content.CENSUS["namespace.worklist"], sent, facts)
    assert (call.items, call.rows) == serves
    admits = publish_requests.label_scope.admits
    seen = _serve(monkeypatch, heads)
    monkeypatch.setattr(publish_requests.label_scope, "admits", admits)  # `_serve` stubs it
    monkeypatch.setattr(publish_requests.label_scope, "scope", scope)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    served = [ROW, OTHER][: len(listed)]
    reads = [(shadow, [ROW, OTHER]), *([("t", served)] if served else [])]
    for held_scope in (as_loaded[call.rows], whole):
        built["scope"] = held_scope
        seen["reads"].clear()
        with per_item_scope.bound(call):
            n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
        assert (n, [e.ref for e in entries]) == (len(listed), listed)
        assert seen["reads"] == reads


# Fails when memory.publish_request finds a row that is no kept row of its caller's: one
# kept for another person, which a holder named in an open request reads and could ask
# others to publish, one kept for a writer identity, a shared one, which holds no kept
# entry, one that carries no label set, or one stored under a target's own name. Each is
# answered by the read by id here, as a caller whose label scope admits it reads it. A
# shared row is asked for by a caller that reads as no person, as with auth off: the
# person of a label with no kept entry is none too, so only the kept entry tells them apart.
@pytest.mark.parametrize(
    ("person", "row", "found"),
    [
        pytest.param(X, {}, True, id="own"),
        pytest.param(
            X, {"input_namespaces": ["t", "user:y@acme.example#kept"]}, False, id="theirs"
        ),
        pytest.param(X, {"input_namespaces": ["t", "user:bot:sa:helper#kept"]}, False, id="a-bots"),
        pytest.param("", {"input_namespaces": ["t"]}, False, id="shared"),
        pytest.param(X, {"label_set_id": 0}, False, id="no-label-set"),
        pytest.param(X, {"namespace": "t"}, False, id="in-target"),
    ],
)
async def test_a_request_finds_only_a_row_kept_for_its_caller(
    monkeypatch: pytest.MonkeyPatch, person: str, row: dict[str, Any], found: bool
) -> None:
    head = _head(**row)

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        assert (memory_id, kw["namespace"]) == (ROW, "t")
        return head

    async def namespace_for_id(org: str, memory_id: str, role: Role, *, strong: bool) -> str:
        return "t"

    monkeypatch.setattr(publish_requests.memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(publish_requests, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: person)
    assert (await publish_requests._own_kept_row("acme", ROW) is head) is found


# Fails when memory.publish_request and the worklist's declined list part on a request bound
# as a transport binds one: a bag of its own (`request_work.begin`) and the op's per-item
# scope (`per_item_scope.resolve`). The handler runs with `_own_kept_row` and
# `id_namespace.namespace_for_id` as written; the read by id answers the id's head where
# `label_scope.admits` keeps it under the namespace's scope as the running call builds it,
# as the list judges it. Of two kept heads the scope reads one's label set: the handler
# answers that row's request and the other as a missing row, and the list names the first
# alone. Fails too when the handler's lookup builds that scope as a read that serves the
# row does: under a bound request it checks the id (`id_namespace.checking_id`).
async def test_a_bound_request_finds_the_rows_its_declined_list_names(
    monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]
) -> None:
    heads = {ROW: _head(version=3), OTHER: _head(memory_id=OTHER, label_set_id=8, version=3)}
    declined = [
        replace(_request(f"r{n}", "u", store.DECLINED), memory_id=mid, closed_at=OPENED)
        for n, mid in enumerate(heads, 1)
    ]
    checks: list[bool] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        if targets is None:
            # The org-wide scope an id's holder lookup reads the heads under.
            return LabelScope(targets=None)
        checks.append(per_item_scope.current().checks_rows)
        return LabelScope(targets=tuple(targets), shadows={"t~derived": (7,)})

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        held = await publish_requests.label_scope.scope(kw["org"], [kw["namespace"]])
        head = heads[memory_id]
        return head if admits(head, held, table="loom.memory") else None

    async def holders(org: str, memory_id: str, **kw: Any) -> list[str]:
        return ["t~derived"]

    async def reach(org: str, namespace: str, role: Role) -> bool:
        return True

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    async def items_of_set(org: str, namespace: str, label_set_id: int) -> Any:
        return 3, ()

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> tuple[str, ...]:
        return ("h@acme.example",)

    def bound(op: str) -> Any:
        request_work.begin()
        facts = per_item_scope.RequestFacts(op=op, transport="http", own_actor=f"human:{X}")
        return per_item_scope.bound(per_item_scope.resolve(content.CENSUS.get(op), None, facts))

    admits = publish_requests.label_scope.admits
    _serve(monkeypatch, heads)
    monkeypatch.setattr(publish_requests.label_scope, "admits", admits)  # `_serve` stubs it
    monkeypatch.setattr(publish_requests.label_scope, "scope", scope)
    monkeypatch.setattr(publish_requests.memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(publish_requests.memory_repo, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "items_of_set", items_of_set)
    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "_own_call", lambda: True)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    found = []
    for mid in heads:
        dry = MemoryPublishRequestInput(org="acme", memory_id=mid, target="u", dry_run=True)
        with bound("memory.publish_request"):
            if (await publish_requests.handle_publish_request(dry)).found:
                found.append(mid)
    assert checks == [True, True]
    with bound("namespace.worklist"):
        n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, [e.target_key for e in entries], found) == (1, [ROW], [ROW])


# Fails when the worklist of a soft-deleted namespace lists a declined request: an op
# addressed by a memory id finds no id held there (`id_namespace.without_soft_deleted`), so
# memory.publish_request answers the row as missing though its kept head is live. Fails too
# when that worklist reads a head, or when the worklist of a namespace that is not deleted
# lists none.
@pytest.mark.parametrize(("deleted", "listed"), [("v", ["r1"]), ("t", [])])
async def test_a_soft_deleted_namespace_lists_no_declined_request(
    monkeypatch: pytest.MonkeyPatch, deleted: str, listed: list[str]
) -> None:
    head = _head(version=3)
    declined = [replace(_request("r1", "u", store.DECLINED), closed_at=OPENED)]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset({deleted})

    async def holders(org: str, memory_id: str, **kw: Any) -> list[str]:
        return ["t"]

    async def reach(org: str, namespace: str, role: Role) -> bool:
        return True

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        return head

    seen = _serve(monkeypatch, {ROW: head})
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(publish_requests.memory_repo, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(publish_requests.memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries]) == (len(listed), listed)
    assert (await publish_requests._own_kept_row("acme", ROW) is head) is bool(listed)
    assert seen["reads"] == ([("t~derived", [ROW]), ("t", [ROW])] if listed else [])


# Fails when the worklist lists a declined request on a guess while the org's soft-deleted
# namespaces cannot be read: the read's failure is the list's, which the worklist answers
# as a kind it could not read (`worklist._unavailable`), and no head is read.
async def test_a_declined_list_fails_while_the_soft_deleted_namespaces_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    declined = [replace(_request("r1", "u", store.DECLINED), closed_at=OPENED)]

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return declined

    async def soft_deleted(org: str) -> frozenset[str]:
        raise BackendUnavailableError("the namespace directory could not be read")

    seen = _serve(monkeypatch, {ROW: _head(version=3)})
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    with pytest.raises(BackendUnavailableError):
        await publish_requests.declined_waiting("acme", "t", 10, None)
    assert seen["reads"] == []


# Fails when a worklist page that holds no declined request of the namespace reads the org's
# soft-deleted namespaces, a head or a label scope: a person with no declined request, or
# with those of rows kept elsewhere alone, is answered from the read of the requests. A page
# that holds one reads the directory once.
async def test_a_page_with_no_declined_request_of_the_namespace_reads_no_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elsewhere = replace(
        _request("r1", "t", store.DECLINED), namespace="u~derived", closed_at=OPENED
    )
    here = replace(_request("r2", "u", store.DECLINED), closed_at=OPENED)
    now: dict[str, list[store.Request]] = {"declined": []}
    asked: list[str] = []

    async def declined_for(org: str, spellings: Any, limit: int) -> list[store.Request]:
        return now["declined"]

    async def soft_deleted(org: str) -> frozenset[str]:
        asked.append(org)
        return frozenset()

    seen = _serve(monkeypatch, {ROW: _head(version=3)})
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(publish_requests.store, "declined_for", declined_for)
    monkeypatch.setattr(publish_requests.labels, "request_person", lambda: X)
    monkeypatch.setattr(publish_requests, "is_bot", lambda: False)
    for declined in ([], [elsewhere]):
        now["declined"] = declined
        assert await publish_requests.declined_waiting("acme", "t", 10, None) == (0, False, [])
    assert (asked, seen["reads"], seen["scopes"]) == ([], [], [])
    now["declined"] = [elsewhere, here]
    n, _, entries = await publish_requests.declined_waiting("acme", "t", 10, None)
    assert (n, [e.ref for e in entries], asked) == (1, ["r2"], ["acme"])


# Fails when the Requests view reads a row or a label set once per request, lists a request
# whose row it is not served at the requested version, or cuts the requests naming the
# caller, which it has no page for.
async def test_the_requests_view_reads_each_shadows_rows_and_every_set_once(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Requested]
) -> None:
    many = [f"00000000-0000-4000-8000-{n:012d}" for n in range(60)]
    named["requests"] = Requested(
        (
            _open("r1", "t"),
            _open("r2", "t", mid=OTHER),
            _open("r3", "u", "u~derived", GONE),
            *(_open(f"m{n}", "t", mid=m) for n, m in enumerate(many)),
        )
    )
    # The second row's head is another version under the same label set.
    found = {
        ROW: _head(memory_key="deploy-day"),
        OTHER: _head(memory_key="b", memory_id=OTHER, content_sha256="d" * 64),
    }
    found.update({m: _head(memory_key=f"k{n}", memory_id=m) for n, m in enumerate(many)})
    seen = _serve(monkeypatch, found)
    set_reads: list[set[tuple[str, int]]] = []

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        set_reads.append(set(wanted))
        return {pair: (3, ()) for pair in wanted}

    monkeypatch.setattr(publish_requests.labels, "items_of_sets", items_of_sets)
    out = await publish_requests.requests_view("acme")
    assert [(r.request_id, r.title) for r in out][:2] == [("r1", "deploy-day"), ("m0", "k0")]
    assert len(out) == 1 + len(many)
    assert seen["reads"] == [("t~derived", [ROW, OTHER, *many]), ("u~derived", [GONE])]
    assert seen["closed"] == [{"r2": store.WITHDRAWN, "r3": store.GONE}]
    assert set_reads == [{("t~derived", 7)}]


def test_the_requested_rows_are_read_from_the_requests_the_caller_passes() -> None:
    first = _open("r1", "t")
    rows = {first.namespace: (first.row,)}
    assert Requested((first,), rows).rows == rows
    assert first.row.version == (ROW, 7, SHA)
    assert namespace_labels.NONE_REQUESTED.requests == ()


async def test_a_request_check_that_cannot_be_made_admits_no_one_as_the_server_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check of a holder whose facts cannot be read admits the holder, or
    refuses it as though the holder had lost its place: a row read through the request
    then answers as missing, marked as the server's failure."""

    async def unread(org: str, target: str) -> bool:
        raise BackendUnavailableError("the grants could not be read")

    monkeypatch.setattr(disclosure, "writes_target", unread)
    request_work.begin()
    assert not await publish_requests.still_holds("acme", _open("r1", "t"))
    assert fail_closed.answered_unverified()


@pytest.mark.parametrize(("rights", "unverified"), [(None, True), (False, False)])
async def test_a_holder_whose_disclosure_rights_cannot_be_read_is_refused_as_the_server_s(
    monkeypatch: pytest.MonkeyPatch, rights: bool | None, unverified: bool
) -> None:
    """Fails when a holder check whose rights read fails (`disclosure.may_disclose`
    answers None) refuses the holder as though it had lost the right, so a row read
    through the request answers as the caller's miss, or when a right not held marks the
    reply the server's."""

    async def writes(org: str, target: str) -> bool:
        return True

    async def entries(org: str, shadow: str, label_set_id: int) -> tuple[str, ...]:
        return tuple(KEPT)

    async def items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 3, ()

    async def may_disclose(org: str, items: Any) -> bool | None:
        return rights

    monkeypatch.setattr(disclosure, "writes_target", writes)
    monkeypatch.setattr(publish_requests, "_entries", entries)
    monkeypatch.setattr(labels, "items_of_set", items)
    monkeypatch.setattr(disclosure, "may_disclose", may_disclose)
    request_work.begin()
    assert not await publish_requests.still_holds("acme", _open("r1", "t"))
    assert fail_closed.answered_unverified() is unverified
