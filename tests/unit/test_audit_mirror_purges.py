"""`audit.mirror_purges`: the `knowledge.document.purged` rows of a namespace's mirrors,
answered to a platform admin under the namespace with `mirror: true` and never under the
mirror's reserved name, so an operator learns which addresses an erasure purged whole there.
It reads none of the namespace's own rows, so platform_admin alone decides it, with no
namespace gate; every other caller is refused alike for every namespace.

The refusals read no store (`RecordingCH` with no route). The read-back tests write the
rows through the writers the erasure and the sync use (`removal_audit.audit_removed`,
`knowledge_mirrors.add_mirror` and `forget_mirrors`) and read them through the handler's
own statements on clickhouse-local, over the production tables."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from loom import cli_audit

from server.auth import authz
from server.core.errors import AuthInsufficientError, CursorInvalidError
from server.insights.api.models_audit import (
    AuditListInput,
    AuditListOutput,
    AuditMirrorPurgesInput,
)
from server.insights.app import audit as handler
from server.insights.app import audit_pages
from server.knowledge.app import hold_release
from server.knowledge.app.removal_audit import (
    DEFERRED,
    PURGED,
    REMOVED,
    RemovedRow,
    address_hmac,
    address_sha256,
    audit_removed,
)
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store import mirrors as knowledge_mirrors
from server.observability import audit
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import acting_as, principal

ORG, NS, OTHER = "acme", "legal", "ops"
MIRROR, FORGOTTEN, OTHERS = "acl-" + "a" * 24, "acl-" + "b" * 24, "acl-" + "c" * 24
ERASURE = "er-7f3c"
OWN_DOC, MIRRORED, REWRITTEN, OLD_COPY = (
    "https://drive.example/own",
    "gdrive://file-1",
    "gdrive://file-2",
    "gdrive://file-3",
)

PLATFORM = principal(Role.PLATFORM_ADMIN, org=ORG, namespaces=("*",), subject="sa:ops")
BELOW = {
    "namespace admin": principal(Role.ADMIN, org=ORG, namespaces=(NS,), service_account=False),
    "org admin": principal(Role.ORG_ADMIN, org=ORG, namespaces=("*",), service_account=False),
    "viewer elsewhere": principal(Role.VIEWER, org=ORG, namespaces=("elsewhere",)),
}
_TARGETS = ("server.insights.app.audit", "server.observability.audit")


def _purge(namespace: str, uri: str, *, older_versions: bool = False) -> RemovedRow:
    """A speaker erasure's purge row, as `speaker_documents` writes it."""
    return RemovedRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        item_type="",
        item_time=None,
        cause="erasure",
        source_name="",
        mechanism="erasure",
        older_versions=older_versions,
    )


@pytest.fixture()
def auth_on() -> Any:
    with patch.object(type(settings), "auth_actually_required", lambda self: True):
        yield


@pytest.fixture()
def unread(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """A client that fails any statement: a refusal reads nothing."""
    return RecordingCH().install(monkeypatch, *_TARGETS)


@pytest.mark.parametrize("caller", list(BELOW))
async def test_a_caller_below_platform_admin_is_refused_alike_for_every_namespace(
    auth_on: None, unread: RecordingCH, caller: str
) -> None:
    """Fails when the refusal reads a store first or words itself by the namespace: a
    namespace admin, whose namespace has a mirror, would tell that it has one, and what
    was purged there would reach a reader the threat model keeps a mirror's counts from."""
    said = set()
    with acting_as(BELOW[caller]):
        for namespace in (NS, OTHER, "never-registered"):
            asked = AuditMirrorPurgesInput(org=ORG, namespace=namespace)
            with pytest.raises(AuthInsufficientError) as refused:
                await handler.handle_audit_mirror_purges(asked)
            said.add(refused.value.message)
    assert len(said) == 1, said
    assert not unread.calls


async def test_a_platform_admin_is_refused_with_auth_off(unread: RecordingCH) -> None:
    """With auth off no token is checked, so a mirror's purges go to nobody, as every
    other read of a mirror answers nothing then."""
    with (
        patch.object(type(settings), "auth_actually_required", lambda self: False),
        acting_as(PLATFORM),
        pytest.raises(AuthInsufficientError),
    ):
        await handler.handle_audit_mirror_purges(AuditMirrorPurgesInput(org=ORG, namespace=NS))
    assert not unread.calls


def test_the_op_is_a_platform_admins_and_audit_list_takes_no_mirror_purges() -> None:
    """Fails when the op is decided by a namespace gate, which refuses a platform admin
    every namespace it holds no platform grant on, or when `audit.list` still takes the
    field, whose VIEWER gate on the namespace would decide the read first."""
    op = OPERATIONS_BY_NAME["audit.mirror_purges"]
    assert (op.required_role, op.skip_namespace_authz) == (Role.PLATFORM_ADMIN, True)
    assert "mirror_purges" not in AuditListInput.model_fields


class _Store:
    """A ClickHouse client that keeps the rows written to `loom.audit_log` and
    `loom.knowledge_mirrors` and answers each read on clickhouse-local over them, in the
    production tables."""

    def __init__(self) -> None:
        self.audit: list[dict[str, Any]] = []
        self.mirrors: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table in ("loom.audit_log", "loom.knowledge_mirrors"), table
        kept = self.audit if table == "loom.audit_log" else self.mirrors
        kept.extend(dict(r) for r in rows)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        audit_rows = [
            {
                **{k: r[k] for k in ("event_type", "org", "namespace", "actor", "subject")},
                "request_id": r["request_id"],
                "row_hash": r["row_hash"],
                "ts": r["ts"].astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            }
            for r in self.audit
        ]
        mirror_rows = [{**r, "version": i + 1} for i, r in enumerate(self.mirrors)]
        setup = [
            ddl("audit_log"),
            ddl("knowledge_mirrors"),
            "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, "
            "request_id, row_hash) SELECT * FROM format(JSONEachRow, 'ts DateTime64(3), "
            "event_type String, org String, namespace String, actor String, subject String, "
            "request_id String, row_hash String', {audit_rows:String})",
            "INSERT INTO loom.knowledge_mirrors (org, namespace, mirror, deleted, version) "
            "SELECT * FROM format(JSONEachRow, 'org String, namespace String, mirror String, "
            "deleted Bool, version UInt64', {mirror_rows:String})",
        ]
        bound = {
            **(params or {}),
            "audit_rows": "\n".join(json.dumps(r) for r in audit_rows),
            "mirror_rows": "\n".join(json.dumps(r) for r in mirror_rows),
        }
        return run(setup, sql, bound)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture()
async def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """The rows of one speaker erasure: a whole purge in `legal`, a whole purge and a purge
    below a rewritten head in its live mirror, and a whole purge in the mirror it had
    before, since forgotten; a removal record in the live mirror; another namespace's purge
    and its mirror's; and a `knowledge.delete` in `legal`. No namespace gate is asked."""
    kept = _Store()
    for target in ("server.core.ch", *_TARGETS):
        monkeypatch.setattr(f"{target}.get_client", lambda: kept)
    await knowledge_mirrors.add_mirror(ORG, NS, FORGOTTEN)
    await knowledge_mirrors.forget_mirrors(ORG, {FORGOTTEN: NS})
    await knowledge_mirrors.add_mirror(ORG, NS, MIRROR)
    await knowledge_mirrors.add_mirror(ORG, OTHER, OTHERS)
    purges = [
        _purge(NS, OWN_DOC),
        _purge(MIRROR, MIRRORED),
        _purge(MIRROR, REWRITTEN, older_versions=True),
        _purge(FORGOTTEN, OLD_COPY),
        _purge(OTHER, OWN_DOC),
        _purge(OTHERS, MIRRORED),
    ]
    await audit_removed(purges, event_type=PURGED, pass_id=ERASURE, actor=SPEAKER_ERASURE_ACTOR)
    await audit_removed(
        [_purge(MIRROR, MIRRORED)], event_type=REMOVED, pass_id=ERASURE, actor="sa:sync"
    )
    await audit.emit_many(
        "knowledge.delete", org=ORG, namespace=NS, actor="ana", subjects=[{"source_uri": OWN_DOC}]
    )
    assert len(kept.audit) == 8 and len(kept.mirrors) == 4

    monkeypatch.setattr(authz, "row_in_scope", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(handler, "gate_row", AsyncMock(side_effect=AssertionError))
    return kept


def _stored(kept: _Store, namespace: str, uri: str, event_type: str = PURGED) -> dict[str, Any]:
    """The audit row written in `namespace` about `uri`, as `audit.list` answers its fields."""
    (row,) = [
        r
        for r in kept.audit
        if (r["namespace"], r["event_type"]) == (namespace, event_type)
        and address_hmac(ORG, namespace, uri) in r["subject"]
    ]
    fields = ("event_type", "org", "namespace", "actor", "subject", "request_id", "row_hash")
    return {"ts": row["ts"].replace(tzinfo=None), **{k: row[k] for k in fields}}


def _by_hash(rows: Any) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: r["row_hash"])


def _answered(out: AuditListOutput) -> list[dict[str, Any]]:
    return _by_hash({**r, "ts": r["ts"].replace(tzinfo=None)} for r in out.model_dump()["rows"])


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@needs_clickhouse
async def test_a_platform_admin_reads_the_mirrors_purges_under_the_namespace(
    auth_on: None, store: _Store
) -> None:
    """Fails when a whole purge an erasure made in a mirror is missing (an operator could
    not take the same document's old copies out of backups kept outside Loom), when a row
    names the mirror, or when the namespace's own rows, the mirror's other rows or another
    namespace's mirror join."""
    with acting_as(PLATFORM):
        out = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS)
        )
    expected = [
        {**_stored(store, mirror, uri), "namespace": NS, "mirror": True}
        for mirror, uri in ((MIRROR, MIRRORED), (MIRROR, REWRITTEN), (FORGOTTEN, OLD_COPY))
    ]
    assert _answered(out) == _by_hash(expected)
    whole = [json.loads(r.subject) for r in out.rows]
    assert sorted((s["address_hmac"], s["purge_cause"], s["pass_id"]) for s in whole) == sorted(
        (address_hmac(ORG, m, u), "erasure", ERASURE)
        for m, u in ((MIRROR, MIRRORED), (MIRROR, REWRITTEN), (FORGOTTEN, OLD_COPY))
    )
    assert not any(address_sha256(u) in r.subject for r in out.rows for u in (MIRRORED, OWN_DOC))
    assert [s.get("older_versions", False) for s in whole].count(True) == 1
    answer = out.model_dump_json()
    assert not any(name in answer for name in (MIRROR, FORGOTTEN, OTHERS))


@needs_clickhouse
async def test_a_page_says_which_rows_are_a_mirrors_whatever_the_fields(
    auth_on: None, store: _Store
) -> None:
    asked = AuditMirrorPurgesInput(org=ORG, namespace=NS, fields=["subject"])
    with acting_as(PLATFORM):
        out = await handler.handle_audit_mirror_purges(asked)
    shown = [r.model_dump() for r in out.rows]
    assert {tuple(sorted(r)) for r in shown} == {("mirror", "subject", "ts")}
    assert [r["mirror"] for r in shown] == [True, True, True]


@needs_clickhouse
async def test_a_namespace_with_no_mirror_answers_the_empty_page(
    auth_on: None, store: _Store
) -> None:
    with acting_as(PLATFORM):
        nothing = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace="never-registered")
        )
    assert nothing == AuditListOutput(rows=[], next_cursor=None)


@needs_clickhouse
async def test_the_mirrors_purges_page_under_a_cursor_bound_to_the_namespace(
    auth_on: None, store: _Store
) -> None:
    """Fails when pages of one row do not reach every purge in the mirrors once through
    their cursors, or when a cursor reads back for another namespace or as an `audit.list`
    cursor."""
    for i, row in enumerate(store.audit):  # one write a row, so a page of one is one row
        row["ts"] += timedelta(seconds=i)
        row["request_id"] = f"r{i}"
    pages: list[list[str]] = []
    cursors: list[str] = []
    with acting_as(PLATFORM):
        while True:
            asked = AuditMirrorPurgesInput(
                org=ORG, namespace=NS, limit=1, cursor=cursors[-1] if cursors else None
            )
            out = await handler.handle_audit_mirror_purges(asked)
            pages.append([r.request_id for r in out.rows])
            if out.next_cursor is None:
                break
            cursors.append(out.next_cursor)
        assert [len(p) for p in pages] == [1, 1, 1]
        expected = [_stored(store, m, u) for m, u in ((MIRROR, MIRRORED), (MIRROR, REWRITTEN))]
        expected.append(_stored(store, FORGOTTEN, OLD_COPY))
        assert sorted(i for p in pages for i in p) == sorted(r["request_id"] for r in expected)
        with pytest.raises(CursorInvalidError):
            await handler.handle_audit_mirror_purges(
                AuditMirrorPurgesInput(org=ORG, namespace=OTHER, limit=1, cursor=cursors[0])
            )
        # The first page's filters under `audit.list`'s name: only the op tells them apart.
        first = AuditMirrorPurgesInput(org=ORG, namespace=NS, limit=1)
        with pytest.raises(CursorInvalidError):
            audit_pages.opened(handler.list_scope(first, "audit.list"), cursors[0])


ADMIN = principal(Role.ADMIN, org=ORG, namespaces=(NS,), subject="ada")


def _admin_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ADMIN` passes `audit.list`'s namespace gates and its admin check, which the `store`
    fixture refuses, as the mirrors' read asks none."""
    monkeypatch.setattr(authz, "row_reach", AsyncMock(return_value=True))
    monkeypatch.setattr(authz, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(handler, "gate_row", AsyncMock(return_value=None))


@needs_clickhouse
async def test_a_document_check_matches_the_keyed_rows_of_the_namespace_and_its_mirrors(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document check does not compute the keyed hash on the server from the
    address it is given, in the namespace, and in each of its mirrors for a platform
    admin's read of their purges (a row binds the namespace it is filed under), or when
    it stops matching a row an earlier build wrote by the address's sha256. Another
    namespace's mirror, which holds a purge of the same address, stays out."""
    _admin_reads(monkeypatch)
    earlier = {"address_sha256": address_sha256(OWN_DOC), "purge_cause": "retention"}
    await audit.emit_many(
        PURGED, org=ORG, namespace=NS, actor="w", subjects=[{**earlier, "pass_id": "p_0"}]
    )
    with acting_as(ADMIN):
        own = await handler.handle_audit_list(
            AuditListInput(org=ORG, namespace=NS, document=OWN_DOC)
        )
    with acting_as(PLATFORM):
        mirrored = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS, document=MIRRORED)
        )
    assert sorted((r.event_type, json.loads(r.subject).get("pass_id")) for r in own.rows) == [
        ("knowledge.delete", None),
        (PURGED, ERASURE),
        (PURGED, "p_0"),
    ]
    assert address_hmac(ORG, NS, OWN_DOC) in (own.document_hmacs or [])
    assert address_sha256(OWN_DOC) in (own.document_sha256s or [])
    [row] = mirrored.rows
    assert (row.namespace, row.mirror, row.event_type) == (NS, True, PURGED)
    assert json.loads(row.subject)["address_hmac"] == address_hmac(ORG, MIRROR, MIRRORED)
    assert set(mirrored.document_hmacs or []) == {
        address_hmac(ORG, m, MIRRORED) for m in (MIRROR, FORGOTTEN)
    }
    assert mirrored.document_sha256_of == {
        address_hmac(ORG, m, MIRRORED): address_sha256(MIRRORED) for m in (MIRROR, FORGOTTEN)
    }


@needs_clickhouse
async def test_a_day_check_matches_the_keyed_and_the_earlier_rows_of_its_documents(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day's check over a namespace that holds both forms leaves out a
    document a row of this build names by its keyed hash or one a row of an earlier build
    names by its sha256, or a later row about either document in the same form, or takes
    in a document of another day or another source."""
    _admin_reads(monkeypatch)
    day = datetime.now(UTC).date()
    at = datetime.combine(day, time(9), UTC)
    keyed, earlier, other_day, other_source = (
        "zoom://acme/meeting-k",
        "zoom://acme/meeting-h",
        "zoom://acme/meeting-d",
        "zoom://acme/meeting-s",
    )

    def removal(uri: str, when: datetime, source: str = "zoom") -> RemovedRow:
        return RemovedRow(ORG, NS, uri, "meeting", when, "retention", source)

    rows = [
        removal(keyed, at),
        removal(other_day, at - timedelta(days=1)),
        removal(other_source, at, "slack"),
    ]
    await audit_removed(rows, event_type=REMOVED, pass_id="p_1", actor="sa:sync")
    await audit_removed(
        [removal(keyed, at)], event_type=PURGED, pass_id="p_2", actor="sa:retention"
    )
    sha = address_sha256(earlier)
    then = {"item_time": at.isoformat(), "item_type": "meeting", "source": "zoom"}
    await audit.emit_many(
        REMOVED,
        org=ORG,
        namespace=NS,
        actor="sa:sync",
        subjects=[{"address_sha256": sha, "cause": "retention", "pass_id": "p_0", **then}],
    )
    await audit.emit_many(
        PURGED,
        org=ORG,
        namespace=NS,
        actor="sa:retention",
        subjects=[{"address_sha256": sha, "purge_cause": "retention", "pass_id": "p_3"}],
    )
    with acting_as(ADMIN):
        out = await handler.handle_audit_list(
            AuditListInput(org=ORG, namespace=NS, document_source="Zoom", document_day=day)
        )
    assert out.document_hmacs == sorted(address_hmac(ORG, NS, u) for u in (keyed, earlier))
    assert out.document_sha256s == [sha]
    assert out.document_sha256_of == {address_hmac(ORG, NS, earlier): sha}
    passes = sorted((r.event_type, json.loads(r.subject)["pass_id"]) for r in out.rows)
    assert passes == [(PURGED, "p_2"), (PURGED, "p_3"), (REMOVED, "p_0"), (REMOVED, "p_1")]


async def _earlier_day_row(event_type: str, uri: str, at: datetime) -> None:
    """A `.removed` or `.deferred` row of `uri` in `NS` as an earlier build wrote it: the
    address's sha256, the source `zoom`, the item time `at`, pass `p_0`."""
    subject = {
        "address_sha256": address_sha256(uri),
        "item_time": at.isoformat(),
        "item_type": "meeting",
        "cause": "retention",
        "pass_id": "p_0",
        "source": "zoom",
    }
    await audit.emit_many(event_type, org=ORG, namespace=NS, actor="sa:sync", subjects=[subject])


async def _day_check(day: date) -> AuditListOutput:
    with acting_as(ADMIN):
        return await handler.handle_audit_list(
            AuditListInput(org=ORG, namespace=NS, document_source="zoom", document_day=day)
        )


@needs_clickhouse
async def test_a_day_check_reads_the_keyed_purge_of_a_document_an_earlier_build_removed(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day's check leaves out the purge row this build wrote of a transcript
    whose `.removed` row an earlier build wrote by its sha256, or does not answer the
    keyed hash's sha256 in `document_sha256_of` so a client groups both rows as one
    transcript. The keyed hash is computed from the sha256 the row holds: no removal
    record is read, so none is needed however long ago the record finished."""
    _admin_reads(monkeypatch)
    day = datetime.now(UTC).date()
    at = datetime.combine(day, time(9), UTC)
    uris = ("zoom://acme/meeting-r", "zoom://acme/meeting-g")
    for uri in uris:
        await _earlier_day_row(REMOVED, uri, at)
        row = RemovedRow(ORG, NS, uri, "meeting", at, "retention", "zoom")
        await audit_removed([row], event_type=PURGED, pass_id=f"p_{uri[-1]}", actor="sa:purge")
    out = await _day_check(day)
    pairs = {address_hmac(ORG, NS, u): address_sha256(u) for u in uris}
    assert out.document_sha256_of == pairs
    assert out.document_hmacs == sorted(pairs)
    assert out.document_sha256s == sorted(pairs.values())
    passes = sorted((r.event_type, json.loads(r.subject)["pass_id"]) for r in out.rows)
    assert passes == [(PURGED, "p_g"), (PURGED, "p_r"), (REMOVED, "p_0"), (REMOVED, "p_0")]


@needs_clickhouse
async def test_a_day_check_reads_the_keyed_release_and_purge_of_a_document_an_earlier_build_deferred(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day's check of a transcript whose `.deferred` row an earlier build
    wrote by its sha256, and whose removal record is gone, leaves out the
    `knowledge.delete` row this build's hold release wrote of it or its purge row, each
    by the keyed hash: the dashboard and `loom audit document` would then answer
    "Deletion deferred by a legal hold" for a transcript deleted for good."""
    _admin_reads(monkeypatch)
    day = datetime.now(UTC).date()
    at = datetime.combine(day, time(9), UTC)
    uri = "zoom://acme/meeting-d"
    await _earlier_day_row(DEFERRED, uri, at)
    record = Removal("r2", "restorable", "retention", "removed", "zoom", "meeting", at, (), "")
    await hold_release._audit_retired(ORG, NS, [replace(record, source_uri=uri)], "p_4")
    row = RemovedRow(ORG, NS, uri, "meeting", at, "retention", "zoom")
    await audit_removed([row], event_type=PURGED, pass_id="p_5", actor="sa:purge")
    # Written a minute apart in this order, as a release and a purge follow a deferral.
    for i, written in enumerate(store.audit):
        written["ts"] = at + timedelta(minutes=i)
    out = await _day_check(day)
    keyed, sha = address_hmac(ORG, NS, uri), address_sha256(uri)
    assert out.document_sha256_of == {keyed: sha}
    events = sorted((r.event_type, json.loads(r.subject)["pass_id"]) for r in out.rows)
    assert events == [("knowledge.delete", "p_4"), (DEFERRED, "p_0"), (PURGED, "p_5")]
    (released,) = [json.loads(r.subject) for r in out.rows if r.event_type == "knowledge.delete"]
    assert released["address_hmacs"] == [keyed] and released["reason"] == "legal_hold_released"
    # As `loom audit document` words the day: one transcript, deleted for good.
    rows = [r.model_dump(mode="json") for r in out.rows]
    [(_, _, members, known)] = cli_audit._day_groups(rows, out.document_sha256_of)
    verdict = cli_audit._verdict(members, {"zoom": "zoom"}, known)
    assert verdict is not None and verdict[0]["event_type"] == PURGED
    assert verdict[1].startswith("Deleted for good")


@needs_clickhouse
async def test_an_address_check_pairs_a_keyed_purge_with_an_earlier_removal(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an address check does not pair each keyed hash with its address's
    sha256: a client then cannot take a keyed purge row's meeting facts from the
    `.removed` row an earlier build wrote of the same address by its sha256."""
    _admin_reads(monkeypatch)
    at = datetime(2026, 11, 4, 15, tzinfo=UTC)
    uri = "zoom://acme/meeting-p"
    await _earlier_day_row(REMOVED, uri, at)
    row = RemovedRow(ORG, NS, uri, "meeting", at, "retention", "zoom")
    await audit_removed([row], event_type=PURGED, pass_id="p_6", actor="sa:purge")
    for i, written in enumerate(store.audit):
        written["ts"] = at + timedelta(days=1, minutes=i)
    with acting_as(ADMIN):
        out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=NS, document=uri))
    assert (out.document_sha256_of or {}).get(address_hmac(ORG, NS, uri)) == address_sha256(uri)
    rows = [r.model_dump(mode="json") for r in out.rows]
    known = cli_audit._known(out.model_dump(mode="json"))
    [purge, removal] = cli_audit.timeline(rows, {"zoom": "recording"}, known)
    assert (purge["label"], removal["label"]) == ("Purged", "Deleted for good")
    assert (purge["item_type"], purge["item_time"]) == ("meeting", removal["item_time"])
