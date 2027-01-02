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
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from loom import cli_audit

from server.auth import authz
from server.core import ch_params, label_scope, request_work
from server.core.errors import AuthInsufficientError, CursorInvalidError, ValidationError
from server.core.label_scope import LabelScope
from server.insights.api.models_audit import (
    AuditListInput,
    AuditListOutput,
    AuditMirrorPurgesInput,
)
from server.insights.app import audit as handler
from server.insights.app import audit_pages
from server.knowledge.app import hold_release
from server.knowledge.app import sources as knowledge_sources
from server.knowledge.app.removal_audit import (
    DEFERRED,
    PURGED,
    REMOVED,
    RemovedRow,
    address_hmac,
    address_sha256,
    audit_removed,
)
from server.knowledge.domain.assigned_source import copy_uri
from server.knowledge.domain.mcp_identity import resource_uri
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_links import document_addresses, slack_link_addresses
from server.knowledge.domain.sources import KnowledgeSource, mirror_uri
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
# The namespace's registrations: Drive sources (one removed, one connected, one whose access
# turned from `mirrored` to `namespace`, one whose copies live in the namespace), a chat
# source, a worker source (its kind `mcp`), and another namespace's Drive source.
DRIVE_ID, RETIRED_ID, SLACK_ID, PLAIN_ID, OTHER_ID = (
    "0b6f5a3e-1c2d-4e5f-8a9b-0c1d2e3f4a5b",
    "1c7a6b4f-2d3e-4f60-9b0c-1d2e3f4a5b6c",
    "2d8b7c50-3e4f-4071-8c1d-2e3f4a5b6c7d",
    "3e9c8d61-4f50-4182-9d2e-3f4a5b6c7d8e",
    "4fad9e72-5061-4293-8e3f-4a5b6c7d8e9f",
)
CONNECTED_ID, SWITCHED_ID, WORKER_ID = (
    "5a0b1c2d-3e4f-4a5b-9c6d-7e8f9a0b1c2d",
    "6b1c2d3e-4f5a-4b6c-8d7e-8f9a0b1c2d3e",
    "7c2d3e4f-5a6b-4c7d-9e8f-9a0b1c2d3e4f",
)


def _registration(name: str, source_id: str, kind: str = "gdrive", **raw: Any) -> dict[str, Any]:
    """A `loom.knowledge_sources` row of `NS`: a native mirrored source unless `raw` says
    otherwise."""
    row = {"namespace": NS, "name": name, "id": source_id, "kind": kind, "source_kind": ""}
    return {**row, "access": "mirrored", "mode": "shared", "active": True, "version": 1, **raw}


SOURCE_ROWS = [
    _registration("drive", DRIVE_ID),
    _registration("old-drive", RETIRED_ID, active=False),
    _registration("mine", CONNECTED_ID, mode="connected"),
    _registration("moved", SWITCHED_ID),
    # The same registration written again with namespace access: a merge keeps only this.
    _registration("moved", SWITCHED_ID, access="namespace", version=2),
    _registration("wiki", PLAIN_ID, access="namespace"),
    _registration("chat", SLACK_ID, kind="slack"),
    _registration("agent", WORKER_ID, kind="", source_kind="mcp", mode="worker"),
    {**_registration("drive", OTHER_ID), "namespace": OTHER},
]
# A Drive file's link as a copy of it is stored, and the copies in the mirrors: each at
# the file's address followed by the id of the source that kept it (`mirror_uri`).
DRIVE_FILE = "https://drive.google.com/file/d/{}/view"
OWN_DOC, MIRRORED, REWRITTEN, OLD_COPY = (
    "https://drive.example/own",
    mirror_uri(DRIVE_FILE.format("1AbC"), DRIVE_ID),
    mirror_uri(DRIVE_FILE.format("2DeF"), DRIVE_ID),
    mirror_uri(DRIVE_FILE.format("3GhI"), RETIRED_ID),
)
TEAM, CHANNEL = "T0123ABCD", "C0123ABCD"
PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p1701234567123456"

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
    production tables, beside the namespaces' source registrations (`SOURCE_ROWS`)."""

    def __init__(self) -> None:
        self.audit: list[dict[str, Any]] = []
        self.mirrors: list[dict[str, Any]] = []
        self.sources = list(SOURCE_ROWS)
        # Each statement read, with its parameters.
        self.read: list[tuple[str, dict[str, Any]]] = []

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
        self.read.append((sql, dict(params or {})))
        source_rows = [{**r, "org": ORG} for r in self.sources]
        setup = [
            ddl("audit_log"),
            ddl("knowledge_mirrors"),
            ddl("knowledge_sources"),
            "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind, "
            "source_kind, access, credential_mode, active, version) SELECT org, namespace, name, "
            "id, kind, source_kind, access, mode, active, version FROM format(JSONEachRow, "
            "'org String, namespace String, name String, id UUID, kind String, "
            "source_kind String, access String, mode String, active Bool, version UInt64', "
            "{source_rows:String})",
            # As a merge leaves the registry: one row a name, its newest.
            "OPTIMIZE TABLE loom.knowledge_sources FINAL",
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
            "source_rows": "\n".join(json.dumps(r) for r in source_rows),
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
    assert out.documents_withheld is None


def _cutting(monkeypatch: pytest.MonkeyPatch, *cut: str) -> None:
    """The caller's label scope of each mirror of `cut` leaves a row out; of any other
    namespace, none."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={t: ("e-1",) for t in targets or () if t in cut})

    monkeypatch.setattr(label_scope, "_loader", load)


def _mirrors_read(kept: _Store) -> list[list[str]]:
    """The mirrors each read of the audit log named."""
    return [p["mirrors"] for sql, p in kept.read if "loom.audit_log" in sql and "mirrors" in p]


@needs_clickhouse
async def test_a_mirror_the_scope_leaves_a_row_of_out_is_not_read_and_the_answer_says_so(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row here names one document by a keyed hash and carries no label. Fails when a
    purge of a mirror whose rows the caller's label scope leaves some of out is served, as
    it may name a copy that scope hides, when the read names that mirror at all, or when
    the answer does not say rows were left out (`documents_withheld`), decided from the
    scope and the mirrors before any row is read. The forgotten mirror, which the scope
    leaves whole, still serves its purge."""
    _cutting(monkeypatch, MIRROR)
    store.read.clear()
    with acting_as(PLATFORM):
        out = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS)
        )
    expected = {**_stored(store, FORGOTTEN, OLD_COPY), "namespace": NS, "mirror": True}
    assert (_answered(out), out.documents_withheld) == ([expected], True)
    assert _mirrors_read(store) and all(m == [FORGOTTEN] for m in _mirrors_read(store))


@needs_clickhouse
async def test_the_answer_notes_the_platform_access_of_the_whole_mirror_alone(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform grant admits the caller on each mirror, which a real scope notes each
    time a read takes it (`namespace_labels._note_taken`). MIRROR's scope leaves a row
    out; FORGOTTEN's leaves none. Fails when the answer leaves a `namespace.platform_access`
    row for MIRROR, whose rows it neither reads nor serves, or none for FORGOTTEN, whose
    purge it serves."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        access = frozenset((org, t) for t in targets or ())
        for pair in sorted(access):
            request_work.note_platform_access(*pair)
        unheld = {MIRROR: ("e-1",)} if targets == (MIRROR,) else {}
        return LabelScope(targets=targets, unheld=unheld, platform_access=access)

    monkeypatch.setattr(label_scope, "_loader", load)
    request_work.begin()
    try:
        with acting_as(PLATFORM):
            out = await handler.handle_audit_mirror_purges(
                AuditMirrorPurgesInput(org=ORG, namespace=NS)
            )
        noted = request_work.take_platform_access()
    finally:
        request_work._current.set(None)
    assert (len(out.rows), out.documents_withheld) == (1, True)
    assert noted == [(ORG, FORGOTTEN)]


@needs_clickhouse
async def test_no_mirror_the_scope_leaves_whole_reads_no_row_and_says_so(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the call reads the audit log though every mirror is cut, as while the
    org's label removals are unread, or answers as a namespace with no purges: an empty
    page with no mark, and with `document` empty hash lists as well."""
    _cutting(monkeypatch, MIRROR, FORGOTTEN)
    store.read.clear()
    with acting_as(PLATFORM):
        out = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS)
        )
        checked = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS, document=MIRRORED)
        )
    assert out == AuditListOutput(rows=[], next_cursor=None, documents_withheld=True)
    assert checked == AuditListOutput(
        rows=[],
        next_cursor=None,
        document_hmacs=[],
        document_sha256s=[],
        document_sha256_of={},
        documents_withheld=True,
    )
    assert _mirrors_read(store) == []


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


def _hashed(forms: Sequence[str], ids: Sequence[str]) -> dict[str, str]:
    """The keyed hash, in each mirror `NS` has had, of each form a mirror check takes:
    `forms` as given and each with the id of each source of `ids`, with its sha256."""
    stored = [*forms, *(mirror_uri(f, sid) for sid in ids for f in forms)]
    return {address_hmac(ORG, m, s): address_sha256(s) for m in (MIRROR, FORGOTTEN) for s in stored}


def _found(mirror: str, *uris: str) -> dict[str, Any]:
    """The hash fields of a check whose page holds the keyed purge rows of `uris` in
    `mirror` alone."""
    sha256_of = {address_hmac(ORG, mirror, u): address_sha256(u) for u in uris}
    return {
        "document_hmacs": sorted(sha256_of),
        "document_sha256s": sorted(sha256_of.values()),
        "document_sha256_of": sha256_of,
    }


def _hash_fields(out: AuditListOutput) -> dict[str, Any]:
    return out.model_dump(include={"document_hmacs", "document_sha256s", "document_sha256_of"})


async def _mirror_check(document: str, **paging: Any) -> AuditListOutput:
    with acting_as(PLATFORM):
        return await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS, document=document, **paging)
        )


def _purged_hmacs(out: AuditListOutput) -> list[str]:
    return sorted(json.loads(r.subject)["address_hmac"] for r in out.rows)


def _registry_reads(kept: _Store) -> list[str]:
    return [sql for sql, _ in kept.read if "loom.knowledge_sources" in sql]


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
    namespace's mirror, which holds a purge of the same address, stays out. A stored
    address names its source, so its check reads no registry."""
    _admin_reads(monkeypatch)
    earlier = {"address_sha256": address_sha256(OWN_DOC), "purge_cause": "retention"}
    await audit.emit_many(
        PURGED, org=ORG, namespace=NS, actor="w", subjects=[{**earlier, "pass_id": "p_0"}]
    )
    with acting_as(ADMIN):
        own = await handler.handle_audit_list(
            AuditListInput(org=ORG, namespace=NS, document=OWN_DOC)
        )
    store.read.clear()
    mirrored = await _mirror_check(MIRRORED)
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
    assert _hash_fields(mirrored) == _found(MIRROR, MIRRORED)
    assert store.read and not _registry_reads(store)


@needs_clickhouse
async def test_a_document_check_finds_no_exclusion_of_a_mirrored_source_s_document(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace admin's check of a document a mirrored source excluded finds
    the exclusion, from the row this build writes, which holds no hash, or from the row an
    earlier build wrote, which keys the address typed, lists it (`add` 1), answers a list
    of no entry (`excluded` 0) and names no label state: each copy in the mirror is shown
    only to the readers its access admits. `loom audit document` answers no deletion for
    it. The exclusion of a document in the namespace is found from either build's row."""
    _admin_reads(monkeypatch)
    link, page = DRIVE_FILE.format("1AbC"), "https://wiki.example/runbook"
    at = {"org": ORG, "namespace": NS, "reason": "other", "remove": 0, "released_hmacs": []}
    mirrored = {**at, "name": "drive", "add": 1, "excluded": 0, "retired": 1}
    owned = {**at, "name": "wiki", "add": 1, "excluded": 1, "retired": 1}
    subjects = [
        {**mirrored, "address_hmacs": [address_hmac(ORG, NS, link)]},
        {"org": ORG, "namespace": NS, "name": "drive", "reason": "other", "excluded": 0},
        {**owned, "address_hmacs": [address_hmac(ORG, NS, page)]},
        {**owned, "address_hmacs": [address_hmac(ORG, NS, page)], "label_hmacs": []},
    ]
    exclude = "knowledge.source.exclude"
    await audit.emit_many(exclude, org=ORG, namespace=NS, actor="ada", subjects=subjects)
    with acting_as(ADMIN):
        checks = [
            await handler.handle_audit_list(AuditListInput(org=ORG, namespace=NS, document=d))
            for d in (link, page)
        ]
    found = [[r for r in out.rows if r.event_type == exclude] for out in checks]
    assert [len(rows) for rows in found] == [0, 2]
    verdicts = [
        cli_audit._verdict(
            [r.model_dump(mode="json") for r in out.rows],
            {"drive": "gdrive", "wiki": "gdrive"},
            cli_audit._known(out.model_dump(mode="json")),
        )
        for out in checks
    ]
    assert verdicts[0] is None
    assert verdicts[1] is not None and verdicts[1][1].startswith("Excluded from wiki")


@needs_clickhouse
async def test_a_drive_link_finds_the_purge_of_each_copy_a_mirrored_source_kept(
    auth_on: None, store: _Store
) -> None:
    """Fails when a pasted Drive link does not find the purge of a copy a mirror stored at
    the link's address followed by its source's id: the check would answer no purge for a
    document an erasure purged, and an operator would keep it in backups. A removed
    source's copy counts, since a purge can follow a removal. The answer names the hashes
    of the page's rows alone."""
    # As a person copies a link: with its query, or in the form another reader opened.
    shared_link = DRIVE_FILE.format("1AbC") + "?usp=sharing"
    removed_link = DRIVE_FILE.format("3GhI").replace("/view", "/edit")
    shared, removed = await _mirror_check(shared_link), await _mirror_check(removed_link)
    assert _purged_hmacs(shared) == [address_hmac(ORG, MIRROR, MIRRORED)]
    assert _purged_hmacs(removed) == [address_hmac(ORG, FORGOTTEN, OLD_COPY)]
    assert all((r.namespace, r.mirror) == (NS, True) for r in [*shared.rows, *removed.rows])
    assert _hash_fields(shared) == _found(MIRROR, MIRRORED)
    assert _hash_fields(removed) == _found(FORGOTTEN, OLD_COPY)


@needs_clickhouse
async def test_a_stored_address_finds_its_copy_in_each_form_of_its_address(
    auth_on: None, store: _Store
) -> None:
    """Fails when a stored address is matched only as typed: the same file's address in
    the form another reader opened, followed by the same source's id, would miss the
    copy the mirror stored."""
    out = await _mirror_check(DRIVE_FILE.format("1AbC").replace("/view", "/edit") + "#" + DRIVE_ID)
    assert _purged_hmacs(out) == [address_hmac(ORG, MIRROR, MIRRORED)]
    assert not _registry_reads(store)


@needs_clickhouse
async def test_a_link_takes_the_ids_of_its_kinds_sources_alone(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link's forms leave out a source of its kind, whatever its access now,
    active or removed, or take in another kind's, another namespace's or a worker
    source's, whose copies are never stored at a link's address: the first misses a
    purge, the second costs hashes and counts toward the bound. A value of no source
    kind's link form, an address or a link on another host, takes every source of the
    namespace, worker sources included."""
    monkeypatch.setattr(knowledge_sources, "slack_team_ids", AsyncMock(return_value=(TEAM,)))
    drive_ids = (DRIVE_ID, RETIRED_ID, CONNECTED_ID, SWITCHED_ID, PLAIN_ID)
    for value, ids in (
        (DRIVE_FILE.format("1AbC"), drive_ids),
        (PERMALINK, (SLACK_ID,)),
        ("doc://own", (*drive_ids, SLACK_ID, WORKER_ID)),
        ("https://example.com/own", (*drive_ids, SLACK_ID, WORKER_ID)),
    ):
        forms = document_addresses(value, slack_team_ids=(TEAM,))
        match = await handler._mirror_match(ORG, NS, value, (MIRROR, FORGOTTEN))
        assert match.sha256_of == _hashed(forms, ids), value


@needs_clickhouse
async def test_a_link_finds_the_copy_of_a_source_whose_access_changed(
    auth_on: None, store: _Store
) -> None:
    """Fails when a Drive link misses the purge of a copy kept by a source whose access
    turned from `mirrored` to `namespace`, once the registry's versions merged (the row
    then holds the new access alone): the answer would hang on merge timing."""
    switched = mirror_uri(DRIVE_FILE.format("5MnO"), SWITCHED_ID)
    await audit_removed([_purge(MIRROR, switched)], event_type=PURGED, pass_id="p_9", actor="e")
    out = await _mirror_check(DRIVE_FILE.format("5MnO"))
    assert _purged_hmacs(out) == [address_hmac(ORG, MIRROR, switched)]
    assert _hash_fields(out) == _found(MIRROR, switched)


@needs_clickhouse
async def test_a_workers_copy_is_found_by_its_stored_address(auth_on: None, store: _Store) -> None:
    """A worker source stores each copy at an address the server builds: an assigned
    source's from the host's document id (`copy_uri`, as `knowledge.source.worker.put`
    stores it), an owner's MCP source's from the resource id (`resource_uri`). Fails when
    the stored address does not find its purge, or reads the registry for it, or when the
    address without its `#<source id>`, of no source kind's link form and so taken with
    every source's id, worker sources included, does not; a Drive link names no such
    address and finds neither."""
    worker = KnowledgeSource(
        org=ORG, namespace=NS, name="agent", kind="mcp", source_id=WORKER_ID, access="mirrored"
    )
    copies = [copy_uri(worker, "1AbC"), resource_uri(WORKER_ID, "notes://1AbC")]
    assert all(c.endswith("#" + WORKER_ID) for c in copies)
    await audit_removed(
        [_purge(MIRROR, c) for c in copies], event_type=PURGED, pass_id="p_12", actor="sa:e"
    )
    for copy in copies:
        for value, reads_registry in ((copy, False), (copy.removesuffix("#" + WORKER_ID), True)):
            store.read.clear()
            out = await _mirror_check(value)
            assert _purged_hmacs(out) == [address_hmac(ORG, MIRROR, copy)], value
            assert _hash_fields(out) == _found(MIRROR, copy), value
            assert bool(_registry_reads(store)) is reads_registry, value
    # The link the worker's document may have at its host finds the native copy alone.
    assert _purged_hmacs(await _mirror_check(DRIVE_FILE.format("1AbC"))) == [
        address_hmac(ORG, MIRROR, MIRRORED)
    ]


@needs_clickhouse
async def test_an_earlier_builds_mirror_purge_is_found_by_its_sha256(
    auth_on: None, store: _Store
) -> None:
    """Before the keyed hash, a mirror's purge row named its copy by the sha256 of the
    stored address, filed under the mirror; every purge of a document an erasure took
    before the upgrade is in that form. Fails when a link or the stored address does not
    find it, or when the answer names it other than by its sha256 alone."""
    copy = mirror_uri(DRIVE_FILE.format("9YzA"), DRIVE_ID)
    earlier = {"address_sha256": address_sha256(copy), "purge_cause": "erasure"}
    await audit.emit_many(
        PURGED, org=ORG, namespace=MIRROR, actor="w", subjects=[{**earlier, "pass_id": "p_0"}]
    )
    for value in (DRIVE_FILE.format("9YzA").replace("/view", "/edit"), copy):
        out = await _mirror_check(value)
        [row] = out.rows
        assert (row.namespace, row.mirror, json.loads(row.subject)) == (
            NS,
            True,
            {**earlier, "pass_id": "p_0"},
        ), value
        assert _hash_fields(out) == {
            "document_hmacs": [],
            "document_sha256s": [address_sha256(copy)],
            "document_sha256_of": {},
        }, value


@needs_clickhouse
async def test_a_registration_an_owners_erasure_deleted_is_found_by_its_stored_address(
    auth_on: None, store: _Store
) -> None:
    """An owner's erasure deletes the registrations of that person's connected sources, so
    a link no longer finds their copies' purges; fails when the stored address, which names
    the source itself, does not find them either."""
    copy = mirror_uri(DRIVE_FILE.format("7StU"), CONNECTED_ID)
    await audit_removed([_purge(MIRROR, copy)], event_type=PURGED, pass_id="p_10", actor="sa:e")
    found = [address_hmac(ORG, MIRROR, copy)]
    assert _purged_hmacs(await _mirror_check(DRIVE_FILE.format("7StU"))) == found
    store.sources = [r for r in store.sources if r["id"] != CONNECTED_ID]
    assert _purged_hmacs(await _mirror_check(DRIVE_FILE.format("7StU"))) == []
    assert _purged_hmacs(await _mirror_check(copy)) == found


@needs_clickhouse
async def test_a_check_past_one_form_field_matches_through_each_of_its_parameters(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check whose hashes outgrow one form field loses the rows of any but
    the first parameter: the hashes of a link with many sources are bound in several, and
    each copy's purge must still answer."""
    monkeypatch.setattr(ch_params, "FIELD_BYTES", 400)
    copies = [mirror_uri(DRIVE_FILE.format("8VwX"), sid) for sid in (DRIVE_ID, SWITCHED_ID)]
    await audit_removed(
        [_purge(MIRROR, c) for c in copies], event_type=PURGED, pass_id="p_11", actor="sa:e"
    )
    out = await _mirror_check(DRIVE_FILE.format("8VwX"))
    assert _purged_hmacs(out) == sorted(address_hmac(ORG, MIRROR, c) for c in copies)
    # The page's read: its keyed hashes and its sha256s each in more than one parameter.
    assert all({"doc_k_1", "doc_h_1"} <= set(b) for _, b in store.read if "doc_k" in b)
    assert any("doc_k" in b for _, b in store.read)


@needs_clickhouse
async def test_a_slack_thread_link_finds_the_purges_of_its_thread_and_day_copies(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Slack message link does not find the purges of both documents it may
    name in a mirror, its thread and its channel day, each stored with the chat source's
    id: an operator names a thread by a message link, as a person shares one."""
    monkeypatch.setattr(knowledge_sources, "slack_team_ids", AsyncMock(return_value=(TEAM,)))
    thread, day = slack_link_addresses(PERMALINK, TEAM)
    copies = [mirror_uri(a, SLACK_ID) for a in (thread, day)]
    await audit_removed(
        [_purge(MIRROR, c) for c in copies], event_type=PURGED, pass_id="p_7", actor="sa:erase"
    )
    out = await _mirror_check(PERMALINK)
    assert _purged_hmacs(out) == sorted(address_hmac(ORG, MIRROR, c) for c in copies)
    assert _hash_fields(out) == _found(MIRROR, *copies)


async def test_a_blank_document_is_refused_before_any_read(
    auth_on: None, unread: RecordingCH
) -> None:
    """Fails when a blank `document` reads a store or answers: read as no filter, it would
    answer every purge as the check, as `audit.list` refuses it for."""
    with acting_as(PLATFORM), pytest.raises(ValidationError):
        await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS, document="  ")
        )


@needs_clickhouse
async def test_a_document_check_of_a_namespace_with_no_mirror_answers_empty_hash_lists(
    auth_on: None, store: _Store
) -> None:
    """Fails when a check of a namespace that never had a mirror answers its hash fields
    null, as a call with no check does: a client then reads a check as a listing."""
    with acting_as(PLATFORM):
        out = await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace="never-registered", document=MIRRORED)
        )
    assert out == AuditListOutput(
        rows=[], next_cursor=None, document_hmacs=[], document_sha256s=[], document_sha256_of={}
    )


@needs_clickhouse
async def test_a_namespace_past_the_source_bound_is_refused_rather_than_answered_in_part(
    auth_on: None, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check of a link with more sources of its kind than one check reads
    answers from some of them (a purge of another's copy would read as none), when
    sources of another kind or worker sources count toward a link's bound, when a link on
    another host, which takes every source, is not held to it, or when the stored
    address, which needs no source ids, is refused."""
    monkeypatch.setattr(handler, "MAX_MIRROR_SOURCES", 1)
    monkeypatch.setattr(knowledge_sources, "slack_team_ids", AsyncMock(return_value=(TEAM,)))
    with pytest.raises(ValidationError) as refused:
        await _mirror_check(DRIVE_FILE.format("1AbC"))
    assert "`<address>#<source id>`" in refused.value.message
    with pytest.raises(ValidationError):
        await _mirror_check("https://example.com/own")
    # The chat source alone: within the bound.
    assert (await _mirror_check(PERMALINK)).rows == []
    assert _purged_hmacs(await _mirror_check(MIRRORED)) == [address_hmac(ORG, MIRROR, MIRRORED)]


@needs_clickhouse
async def test_a_document_checks_cursor_reads_back_only_under_its_document(
    auth_on: None, store: _Store
) -> None:
    """Fails when the cursor of a check's page reads back under another document or under
    none, where it would page another listing, or when it does not reach the check's next
    row."""
    await audit_removed(
        [_purge(MIRROR, MIRRORED, older_versions=True)],
        event_type=PURGED,
        pass_id="p_8",
        actor="sa:erase",
    )
    for i, row in enumerate(store.audit):  # one write a row, so a page of one is one row
        row["ts"] += timedelta(seconds=i)
        row["request_id"] = f"r{i}"
    first = await _mirror_check(MIRRORED, limit=1)
    assert first.next_cursor is not None and len(first.rows) == 1
    second = await _mirror_check(MIRRORED, limit=1, cursor=first.next_cursor)
    assert {r.request_id for r in [*first.rows, *second.rows]} == {
        r["request_id"]
        for r in store.audit
        if r["namespace"] == MIRROR
        and r["event_type"] == PURGED
        and address_hmac(ORG, MIRROR, MIRRORED) in r["subject"]
    }
    with pytest.raises(CursorInvalidError):
        await _mirror_check(REWRITTEN, limit=1, cursor=first.next_cursor)
    with acting_as(PLATFORM), pytest.raises(CursorInvalidError):
        await handler.handle_audit_mirror_purges(
            AuditMirrorPurgesInput(org=ORG, namespace=NS, limit=1, cursor=first.next_cursor)
        )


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
