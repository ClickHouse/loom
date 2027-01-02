"""`erasure.suppressions_list` and `erasure.suppressions_remove` over the production
tables on clickhouse-local: entries newest first with what each kept out (from the
namespace's `speaker.suppressed` audit rows), Find by email by the email's hash, cursors
bound to the namespace and the email, the requester only where `saga_view` admits the
caller, the documents each entry keeps out whole, a removal that writes the entry's next
version so the suppressor no longer applies it, and one that lets one document back."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import context as auth_context
from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core import ch as ch_core
from server.core import label_scope, request_work
from server.core.errors import NotFoundError, ValidationError
from server.core.label_scope import LabelScope
from server.erasure.api.models_speaker import (
    ErasureSuppressionsListInput,
    ErasureSuppressionsRemoveInput,
)
from server.erasure.app import speaker_entries, suppressions
from server.erasure.domain import keep_out
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app import document_state, source_locate, suppression
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.suppression import SUPPRESSED_EVENT
from server.observability import degradations
from server.observability.audit import audit_row
from server.operations.base import Role
from server.settings import settings
from tests.unit import speaker_world as sw
from tests.unit.claims_fake import memory_claims
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "o"
NS = "eng"
MIRROR = "acl-0123456789abcdef01234567"
ANA = "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11"
BEN = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"
ANA_ENTRY = speaker_entries.entry_id_of(ANA, NS)
BEN_ENTRY = speaker_entries.entry_id_of(BEN, NS)
DEC_3 = datetime(2026, 12, 3, 10, 12)
DEC_5 = datetime(2026, 12, 5, 9, 0)


def _auth(roles: tuple[Role, ...] = (Role.ORG_ADMIN,)) -> AuthInfo:
    return AuthInfo(
        subject="dana@acme.com", org=ORG, namespaces=("*",), roles=roles, is_service_account=False
    )


def _entry(erasure_id: str, created_at: datetime, *, email: str, reference: str) -> dict[str, Any]:
    """One active entry as the saga's `speaker.suppress` writes it, at `created_at`, every
    column the release reads filled in."""
    return {
        "org": ORG,
        "namespace": NS,
        "entry_id": speaker_entries.entry_id_of(erasure_id, NS),
        "erasure_id": erasure_id,
        "reference": reference,
        "email_sha256": [person_hash(ORG, "email", email)],
        "slack_id_sha256": [person_hash(ORG, "slack_id", "T01:U02")],
        "name_sha256": [person_hash(ORG, "name", "Ana Ruiz")],
        "title_token_sha256": [person_hash(ORG, "name", "Ruiz")],
        "retitled_sha256": [address_sha256("zoom://m/2")],
        "selected": {address_sha256("slack://t/1"): ["a1", "b2"]},
        "kept_titles": [address_sha256("gdrive://f/4")],
        "decision_reach": [NS],
        "include_naming_decisions": 1,
        "retitle_later": 1,
        "uid_sha256": [person_hash(ORG, "uid", f"github:{email.partition('@')[0]}-dev")],
        "added_sha256": [address_sha256("gdrive://f/5")],
        "form_sha256": [person_hash(ORG, "form", email)],
        "unit_sha256": [address_sha256("slack://t/6")],
        "limited": 1,
        "counts": json.dumps({"emails": 1, "slack_user_ids": 0, "speaker_names": 1}),
        "state": "active",
        "created_at": created_at.isoformat(sep=" "),
        "version": 1,
    }


def _dropped(entry_id: str, uri: str, turns: int, at: datetime, *, ns: str = NS) -> dict[str, Any]:
    """A `speaker.suppressed` row as `suppression.audit_dropped` writes it."""
    subject = {
        "entry_id": entry_id,
        "erasure_id": ANA,
        "address_sha256": address_sha256(uri),
        "turns": turns,
        "comments": 0,
        "source_id": "src-1",
        "reason": "excluded: person",
    }
    return audit_row(SUPPRESSED_EVENT, ORG, ns, "process:sync", subject, ts=at)


async def _change_history_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The `speaker.suppressed` rows Ana's entry writes, by her login `ana-dev`, over two
    change-history passes of change 7, as each writer writes them: its history row, two
    of her review comments on it, then its item row."""
    from server.code.app.pr_keep_out import WORKER_ACTOR, KeepOut

    at = datetime(2026, 12, 8, 8, 0)
    rows: list[dict[str, Any]] = []

    async def emit_many(event: str, *, org: str, namespace: str, actor: str, **kw: Any) -> None:
        rows.extend(audit_row(event, org, namespace, actor, s, ts=at) for s in kw["subjects"])

    monkeypatch.setattr(suppression.audit, "emit_many", emit_many)
    ana = _entry(ANA, DEC_3, email="ana@acme.com", reference="PRIV-4411") | {"limited": 0}
    cfg = repo_config(
        org=ORG, namespace=NS, repo="acme/app", git_remote="https://github.com/acme/app.git"
    )
    entries = [speaker_entries.decode(ORG, ana)]
    keep = KeepOut(cfg, WORKER_ACTOR, suppression.Suppressor.of(ORG, entries))
    for _ in range(2):
        for table, written in (
            ("code_pr_history", [{"pr_number": 7, "author": "ana-dev", "title": "t"}]),
            ("code_pr_reviews", [{"pr_number": 7, "author": "ana-dev", "body": "b"}] * 2),
            ("code_gh_items", [{"number": 7, "is_pr": True, "author": "ana-dev", "title": "t"}]),
        ):
            await keep.blank(table, [dict(r) for r in written])
            await keep.audit()
    return rows


def _ledger(
    erasure_id: str, namespaces: list[str], *, days_ago: int = 1, later_key: bool = False
) -> dict[str, Any]:
    """The erasure's ledger row, its scope stored as `prepare` writes it; `later_key` adds
    a key this build does not know, as a later build may write one."""
    requested = (datetime.now(UTC) - timedelta(days=days_ago)).replace(microsecond=0, tzinfo=None)
    scope = json.loads(sw.stored(sw.request(namespaces=namespaces), org=ORG))
    return {
        "id": erasure_id,
        "org": ORG,
        "scope_type": "speaker",
        "scope_value": json.dumps(scope | ({"added_later": True} if later_key else {})),
        "requester": "human:dana@acme.com",
        "status": "completed",
        "requested_at": requested.isoformat(sep=" "),
        "version": 1,
    }


class _TypedCH(KeptCH):
    """KeptCH that reads each inserted row by its table's column types: inference cannot
    read an entry's `selected` Map."""

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: Any = None,
        *,
        required_columns: Any = frozenset(),
    ) -> None:
        database, name = table.split(".")
        described = await self.query_all(
            "SELECT name, type FROM system.columns WHERE database = {db:String}"
            " AND table = {t:String}",
            {"db": database, "t": name},
        )
        types = {r["name"]: r["type"] for r in described}
        for r in rows:
            cols = ", ".join(r)
            structure = ", ".join(f"{c} {types[c]}" for c in r).replace("'", "\\'")
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols}) SELECT {cols}"
                f" FROM format(JSONEachRow, '{structure}', $${data}$$)"
            )


@pytest.fixture
async def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Ana's entry (Dec 3) and Ben's (Dec 5), Ana's drops in three documents (one of them
    in the mirror), and both erasures' ledger rows; an org admin calls."""
    ch = _TypedCH(
        tmp_path,
        ddl("speaker_suppressions"),
        ddl("audit_log"),
        ddl("erasure_requests"),
        ddl("documents"),
    )
    await ch.insert(
        store.TABLE,
        [
            _entry(ANA, DEC_3, email="ana@acme.com", reference="PRIV-4411"),
            _entry(BEN, DEC_5, email="ben@acme.com", reference=""),
        ],
    )
    await ch.insert(
        "loom.audit_log",
        [
            # The same thread written three times: counted once, at its largest drop.
            _dropped(ANA_ENTRY, "slack://t/1", 3, datetime(2026, 12, 4, 8, 0)),
            _dropped(ANA_ENTRY, "slack://t/1", 4, datetime(2026, 12, 6, 8, 0)),
            _dropped(ANA_ENTRY, "slack://t/1", 4, datetime(2026, 12, 7, 8, 0)),
            _dropped(ANA_ENTRY, "zoom://m/2", 2, datetime(2026, 12, 9, 8, 0)),
            # A mirrored source's copy: filed under the mirror, counted for nobody.
            _dropped(ANA_ENTRY, "gdrive://f/3", 9, datetime(2026, 12, 10, 8, 0), ns=MIRROR),
            *await _change_history_rows(monkeypatch),
        ],
    )
    await ch.insert("loom.erasure_requests", [_ledger(ANA, [NS]), _ledger(BEN, [NS, "vault"])])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    memory_claims(monkeypatch)  # a Remove's claim on the entry, without a lease table
    monkeypatch.setattr(auth_context, "current_auth", _auth)

    async def _hidden(org: str) -> list[str]:
        return ["vault"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return []

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(sharing, "readable", _readable)
    return ch


async def _list(**kw: Any) -> Any:
    return await suppressions.handle_erasure_suppressions_list(
        ErasureSuppressionsListInput(org=ORG, namespace=kw.pop("namespace", NS), **kw)
    )


async def _remove(entry_id: str, confirm: str) -> Any:
    return await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(org=ORG, namespace=NS, entry_id=entry_id, confirm=confirm)
    )


async def test_entries_are_listed_newest_first_with_what_each_kept_out(kept: KeptCH) -> None:
    out = await _list()
    assert [e.entry_id for e in out.entries] == [BEN_ENTRY, ANA_ENTRY]
    assert out.next_cursor is None
    ben, ana = out.entries
    assert (ben.turns_dropped, ben.documents_dropped, ben.last_dropped_at) == (0, 0, None)
    assert (ana.erasure_id, ana.reference, ana.created_at.replace(tzinfo=None)) == (
        ANA,
        "PRIV-4411",
        DEC_3,
    )
    assert ana.identifiers.model_dump() == {
        "emails": 1,
        "slack_user_ids": 0,
        "speaker_names": 1,
        "upstream_ids": 1,
    }
    assert ana.retitle_later is True
    # 3, 4, 4 for the thread and 2 for the meeting; the mirror's 9 is not the namespace's.
    # Change 7 over two passes: its own text once (history and item rows) and two review
    # comments, in no document.
    assert (ana.turns_dropped, ana.comments_dropped, ana.documents_dropped) == (6, 3, 2)
    assert ana.last_dropped_at is not None
    assert ana.last_dropped_at.replace(tzinfo=None) == datetime(2026, 12, 9, 8, 0)
    # No hash of the person is answered.
    answered = out.model_dump_json()
    assert person_hash(ORG, "email", "ana@acme.com") not in answered
    assert person_hash(ORG, "uid", "github:ana-dev") not in answered


async def test_a_page_ends_with_a_cursor_that_reads_the_next_one(kept: KeptCH) -> None:
    first = await _list(limit=1)
    assert [e.entry_id for e in first.entries] == [BEN_ENTRY]
    assert first.next_cursor
    second = await _list(limit=1, cursor=first.next_cursor)
    assert [e.entry_id for e in second.entries] == [ANA_ENTRY]
    assert second.next_cursor is None


async def test_a_cursor_pages_no_other_namespace_or_email(kept: KeptCH) -> None:
    first = await _list(limit=1)
    with pytest.raises(ValidationError) as other_ns:
        await _list(namespace="ops", limit=1, cursor=first.next_cursor)
    assert other_ns.value.code == "VALIDATION_FAILED"
    with pytest.raises(ValidationError):
        await _list(limit=1, cursor=first.next_cursor, person_email="ben@acme.com")


async def test_find_by_email_lists_the_entry_whose_emails_hold_its_hash(kept: KeptCH) -> None:
    out = await _list(person_email="Ana@Acme.com")
    assert [e.entry_id for e in out.entries] == [ANA_ENTRY]
    assert (await _list(person_email="carol@acme.com")).entries == []


def test_an_email_without_an_at_sign_is_refused() -> None:
    with pytest.raises(pydantic.ValidationError, match="person_email"):
        ErasureSuppressionsListInput(org=ORG, namespace=NS, person_email="ana")


async def test_the_requester_is_served_only_where_the_caller_reads_the_erasure(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[list[str]] = []
    real = ledger.speaker_requesters

    async def _spy(org: str, ids: list[str], **kw: Any) -> Any:
        reads.append(list(ids))
        return await real(org, ids, **kw)

    views: list[str] = []

    async def _hidden(org: str) -> list[str]:
        views.append(org)
        return ["vault"]

    monkeypatch.setattr(ledger, "speaker_requesters", _spy)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    out = {e.entry_id: e for e in (await _list()).entries}
    # One ledger read, and one view read for the page's two scopes.
    assert reads == [sorted([ANA, BEN])]
    assert views == [ORG]
    assert out[ANA_ENTRY].requester == "human:dana@acme.com"
    # Ben's erasure also names a restricted namespace hidden from the caller: the entry
    # is listed, its requester is not.
    assert out[BEN_ENTRY].requester == ""


async def test_a_view_a_failed_read_cut_serves_no_requester_and_says_so(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page's view a failed read cut is taken as whole: the requester of an
    erasure the cut view still reaches would be served, unmarked. Every entry is listed
    with no requester, and the answer is the server's."""
    from contextvars import ContextVar

    from server.auth import fail_closed
    from server.erasure.app import speaker_authz

    marks: list[None] = []

    async def _hidden(org: str) -> list[str]:
        fail_closed.note_unreadable()  # the grant on a restricted namespace was unread
        return ["vault"]

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(speaker_authz, "note_answered_unverified", lambda: marks.append(None))
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    out = {e.entry_id: e for e in (await _list()).entries}
    assert sorted(out) == sorted([ANA_ENTRY, BEN_ENTRY])
    assert [out[ANA_ENTRY].requester, out[BEN_ENTRY].requester] == ["", ""]
    assert marks == [None]


CAL = "5c7d9e1f-3a4b-4c6d-8e0f-1a2b3c4d5e6f"
DEE = "7e9f0a1b-5c6d-4e8f-9a0b-2c3d4e5f6a7b"
CAL_ENTRY = speaker_entries.entry_id_of(CAL, NS)
DEE_ENTRY = speaker_entries.entry_id_of(DEE, NS)


def _unreadable(erasure_id: str) -> dict[str, Any]:
    """A ledger row whose stored scope the parser refuses and whose namespaces are a
    string, which reads as holding no namespace."""
    row = _ledger(erasure_id, [NS], later_key=True)
    return row | {"scope_value": json.dumps(json.loads(row["scope_value"]) | {"namespaces": NS})}


async def test_a_scope_the_parser_refuses_serves_its_requester_to_an_org_admin_it_shows_to(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the requester of an erasure whose stored scope the parser refuses is
    served by the caller's role alone, or decided as one whose namespaces the parser reads:
    as `saga_view` serves such an erasure, an org-wide admin reads it through a view that
    reaches every namespace it holds, and nobody when they cannot be read, since every view
    leaves out the collections its caller may not read. An admin of a namespace it names
    reads it under no view. A cut view serves no requester, a parsable erasure's included,
    and marks the answer once."""
    from contextvars import ContextVar

    from server.auth import authz, fail_closed
    from server.erasure.app import speaker_authz

    await kept.insert(
        store.TABLE,
        [
            _entry(CAL, DEC_3, email="cal@acme.com", reference=""),
            _entry(DEE, DEC_3, email="dee@acme.com", reference=""),
        ],
    )
    refused = [
        _ledger(ANA, [NS], later_key=True),
        _ledger(BEN, [NS, "vault"], later_key=True),
        _unreadable(CAL),
    ]
    dana = "human:dana@acme.com"
    await kept.execute("TRUNCATE TABLE loom.erasure_requests")
    await kept.insert("loom.erasure_requests", refused)
    # The fixture's whole view hides `vault`: the unreadable scope may name it.
    out = {e.entry_id: e.requester for e in (await _list()).entries}
    assert out == {ANA_ENTRY: dana, BEN_ENTRY: "", CAL_ENTRY: "", DEE_ENTRY: ""}
    # An org admin's view that hides no namespace serves the two whose namespaces it reads.
    monkeypatch.setattr(auth_context, "current_auth", lambda: _auth((Role.ORG_ADMIN,)))
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _no_hidden)
    out = {e.entry_id: e.requester for e in (await _list()).entries}
    assert out == {ANA_ENTRY: dana, BEN_ENTRY: dana, CAL_ENTRY: "", DEE_ENTRY: ""}

    async def _admin_of_eng(org: str, ns: str, role: Role, **_k: Any) -> bool:
        return ns == NS

    eng_admin = AuthInfo(
        subject="eli@acme.com",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    # A view that hides no namespace: only the parser's refusal keeps the requesters back.
    monkeypatch.setattr(auth_context, "current_auth", lambda: eng_admin)
    monkeypatch.setattr(authz, "row_in_scope", _admin_of_eng)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _no_hidden)
    out = {e.entry_id: e.requester for e in (await _list()).entries}
    assert set(out.values()) == {""}
    await kept.execute("TRUNCATE TABLE loom.erasure_requests")
    await kept.insert("loom.erasure_requests", [_ledger(ANA, [NS])])
    out = {e.entry_id: e.requester for e in (await _list()).entries}
    assert out[ANA_ENTRY] == dana

    async def _cut(org: str) -> list[str]:
        fail_closed.note_unreadable()  # the grant on a restricted namespace was unread
        return ["vault"]

    marks: list[None] = []
    await kept.execute("TRUNCATE TABLE loom.erasure_requests")
    await kept.insert("loom.erasure_requests", [*refused, _ledger(DEE, [NS])])
    monkeypatch.setattr(auth_context, "current_auth", _auth)
    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _cut)
    monkeypatch.setattr(speaker_authz, "note_answered_unverified", lambda: marks.append(None))
    out = {e.entry_id: e.requester for e in (await _list()).entries}
    assert set(out.values()) == {""}
    assert marks == [None]


async def _no_hidden(org: str) -> list[str]:
    return []


async def test_no_requester_once_the_erasures_record_is_past_the_ledgers_days(
    kept: KeptCH,
) -> None:
    await kept.execute("TRUNCATE TABLE loom.erasure_requests")
    await kept.insert("loom.erasure_requests", [_ledger(ANA, [NS], days_ago=100)])
    out = {e.entry_id: e for e in (await _list()).entries}
    assert out[ANA_ENTRY].requester == ""


async def test_remove_without_the_typed_id_writes_nothing(kept: KeptCH) -> None:
    with pytest.raises(ValidationError) as refused:
        await _remove(ANA_ENTRY, "")
    assert refused.value.to_detail()["code"] == "CONFIRM_REQUIRED"
    assert refused.value.message == (
        f"{suppressions.RETURNS} Type the entry id in confirm to remove it."
    )
    row = await store.entry(ORG, NS, ANA_ENTRY)
    assert row is not None and row["state"] == "active"


async def test_remove_of_an_unknown_entry_is_not_found(kept: KeptCH) -> None:
    unknown = speaker_entries.entry_id_of(str(uuid.uuid4()), NS)
    with pytest.raises(NotFoundError) as missing:
        await _remove(unknown, unknown)
    assert missing.value.code == "RESOURCE_NOT_FOUND"


async def test_remove_writes_the_next_version_and_the_suppressor_drops_the_entry(
    kept: KeptCH,
) -> None:
    read = f"SELECT * FROM {store.TABLE} FINAL WHERE entry_id = {{id:String}}"
    [before] = await kept.query_all(read, {"id": ANA_ENTRY})
    out = await _remove(ANA_ENTRY, ANA_ENTRY)
    assert (out.removed, out.returns) == (True, suppressions.RETURNS)
    [row] = await kept.query_all(read, {"id": ANA_ENTRY})
    assert (row["state"], row["removed_by"]) == ("removed", "human:dana@acme.com")
    assert row["removed_at"] is not None and row["version"] > before["version"]
    # Every other column, one added later included, is the entry's: a release on a legal
    # hold still reads the labels it erases and whether naming decisions go.
    unchanged = row.keys() - {"state", "removed_by", "removed_at", "version"}
    assert {c: row[c] for c in unchanged} == {c: before[c] for c in unchanged}
    assert before["selected"] and before["include_naming_decisions"] == 1
    assert [e.entry_id for e in (await _list()).entries] == [BEN_ENTRY]
    # The rows the suppressor decodes (`speaker_entries.active_entries`, faked in conftest).
    assert [r["entry_id"] for r in await store.active_entries(ORG, NS, limit=10)] == [BEN_ENTRY]
    again = await _remove(ANA_ENTRY, ANA_ENTRY)
    assert (again.removed, again.returns) == (False, suppressions.RETURNS)


async def test_a_writes_content_test_reads_only_the_active_entries_that_erased_its_address(
    kept: KeptCH,
) -> None:
    """`entries_erased_whole_at`, the one read a write that applies no suppressor makes (a
    worker's put, a move, an upload): the active entries whose `added_sha256` holds the
    address, in creation order, and none once an entry is removed."""
    at = address_sha256("gdrive://f/5")

    async def erased(address: str, ns: str = NS) -> list[str]:
        rows = await store.entries_erased_whole_at(ORG, ns, address, limit=10)
        return [r["entry_id"] for r in rows]

    assert await erased(at) == [ANA_ENTRY, BEN_ENTRY]
    assert await erased(address_sha256("gdrive://f/6")) == []
    assert await erased(at, "vault") == []
    await _remove(ANA_ENTRY, ANA_ENTRY)
    assert await erased(at) == [BEN_ENTRY]


def _document(uri: str, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "content": "",
        "version": 1,
        "superseded_at": "2026-12-08 08:00:00" if deleted else None,
    }


async def test_the_list_counts_the_documents_an_entry_keeps_out_whole(kept: KeptCH) -> None:
    """Each entry's added address is counted while the namespace stores no live document at
    it: none, or a deleted one; once a live document is stored there it is not. A limited
    entry says what it keeps out; neither answer names an address or its hash."""
    out = {e.entry_id: e for e in (await _list()).entries}
    assert out[ANA_ENTRY].documents_held_out == out[BEN_ENTRY].documents_held_out == 1
    assert out[ANA_ENTRY].limited_to_added_rows is True
    assert out[ANA_ENTRY].limited_line == keep_out.LIMITED_LINE
    await kept.insert("loom.documents", [_document("gdrive://f/5", deleted=True)])
    assert {e.documents_held_out for e in (await _list()).entries} == {1}
    await kept.insert("loom.documents", [_document("gdrive://f/5") | {"version": 2}])
    answered = await _list()
    assert {e.documents_held_out for e in answered.entries} == {0}
    assert address_sha256("gdrive://f/5") not in answered.model_dump_json()
    assert "gdrive://f/5" not in answered.model_dump_json()


async def test_a_document_the_label_condition_hides_counts_as_one_not_stored(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live document at an entry's added address that carries a removal the caller does
    not hold answers as an address that holds nothing, as Check a link answers it: the
    count confirms no document the caller cannot read. Once the caller holds the removal,
    the document is stored."""
    removal = "vault#1:everyone"
    unheld = {NS: (removal,)}

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld=dict(unheld))

    monkeypatch.setattr(label_scope, "_loader", load)
    at = address_sha256("gdrive://f/5")
    await kept.insert("loom.documents", [_document("gdrive://f/5") | {"reach_removed": [removal]}])
    assert {e.documents_held_out for e in (await _list()).entries} == {1}
    assert await document_state.stored_at(ORG, NS, [at]) == frozenset()
    unheld.clear()
    assert {e.documents_held_out for e in (await _list()).entries} == {0}
    assert await document_state.stored_at(ORG, NS, [at]) == {at}


async def test_the_dropped_figures_count_only_the_documents_the_callers_labels_admit(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a label scope that leaves rows of the namespace out, an entry's turns,
    documents and last drop count only its drops in a document the condition admits, a
    deleted one too: not the meeting that carries a removal the caller does not hold, nor
    a meeting no document row holds any more. The change-history comments, in no document,
    still count, and the statement holds the request's store figures back. Once the caller
    holds the removal, every drop counts, and the figures are kept."""
    removal = "vault#1:everyone"
    unheld = {NS: (removal,)}

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld=dict(unheld))

    monkeypatch.setattr(label_scope, "_loader", load)
    await kept.insert(
        "loom.documents",
        [
            _document("slack://t/1"),
            _document("zoom://m/2") | {"reach_removed": [removal]},
            _document("gdrive://f/9", deleted=True),
        ],
    )
    await kept.insert(
        "loom.audit_log",
        [
            _dropped(ANA_ENTRY, "gdrive://f/9", 1, datetime(2026, 12, 10, 8, 0)),
            _dropped(ANA_ENTRY, "zoom://m/8", 5, datetime(2026, 12, 11, 8, 0)),
        ],
    )

    async def figures() -> tuple[tuple[int, int, int, datetime | None], bool]:
        with request_work.http_owner({}):
            request_work.begin()
            [got] = (await store.dropped_counts(ORG, NS, [ANA_ENTRY])).values()
            held = request_work.store_parts_withheld()
        last = got.last.replace(tzinfo=None) if got.last else None
        return (got.turns, got.comments, got.documents, last), held

    # The thread's 4 and the deleted document's 1; change 7's comments, on Dec 8.
    assert await figures() == ((5, 3, 2, datetime(2026, 12, 10, 8, 0)), True)
    [ana] = [e for e in (await _list()).entries if e.entry_id == ANA_ENTRY]
    assert (ana.turns_dropped, ana.comments_dropped, ana.documents_dropped) == (5, 3, 2)
    unheld.clear()
    assert await figures() == ((12, 3, 4, datetime(2026, 12, 11, 8, 0)), False)


async def test_a_held_out_count_that_cannot_be_read_leaves_the_entries_listed(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The count runs under its own short bound; one that fails or runs past it answers the
    page without the count, noted in `degraded` and logged, so the entries and their Remove
    stay."""
    bounds: list[float] = []

    async def stored_at(org: str, namespace: str, hashes: Any) -> frozenset[str]:
        bounds.append(ch_core.class_timeout_s("read"))
        raise TimeoutError

    monkeypatch.setattr(document_state, "stored_at", stored_at)
    degradations.begin()
    out = await _list()
    assert {e.entry_id: e.documents_held_out for e in out.entries} == {
        ANA_ENTRY: None,
        BEN_ENTRY: None,
    }
    assert bounds == [settings.erasure_held_out_read_s]
    [note] = degradations.current()
    assert note.startswith("erasure.suppressions_list: held_out_unread")
    [logged] = [r for r in caplog.records if r.name == suppressions.__name__]
    assert logged.levelname == "WARNING" and logged.exc_info is not None


async def test_the_held_out_count_runs_beside_the_page_under_one_deadline(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count is read while the page's other reads run, and one deadline covers all its
    statements: a count still waiting past it answers None, noted, and what each entry kept
    out is still read."""
    counting = asyncio.Event()
    dropped_counts = store.dropped_counts

    async def dropped_once_the_count_runs(*args: Any) -> Any:
        await asyncio.wait_for(counting.wait(), 5)  # a count read after these never sets it
        return await dropped_counts(*args)

    async def stored_at(org: str, namespace: str, hashes: Any) -> frozenset[str]:
        counting.set()
        await asyncio.sleep(60)
        return frozenset()

    monkeypatch.setattr(store, "dropped_counts", dropped_once_the_count_runs)
    monkeypatch.setattr(document_state, "stored_at", stored_at)
    monkeypatch.setattr(settings, "erasure_held_out_read_s", 0.05)
    degradations.begin()
    out = {e.entry_id: e for e in (await _list()).entries}
    assert {e.documents_held_out for e in out.values()} == {None}
    assert out[ANA_ENTRY].turns_dropped > 0
    [note] = degradations.current()
    assert note.startswith("erasure.suppressions_list: held_out_unread")


async def test_letting_one_document_back_drops_its_hash_and_keeps_the_entry(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's next version holds every column it held but the one address; the
    document's content test no longer finds this entry, the other entry still holds it,
    and the person's words stay out of the documents the entry keeps them out of."""

    async def resolve_entry(org: str, namespace: str, given: str) -> source_locate.Resolved:
        return source_locate.Resolved((("drive", "gdrive://f/5"),), "", ())

    monkeypatch.setattr(source_locate, "resolve_entry", resolve_entry)
    read = f"SELECT * FROM {store.TABLE} FINAL WHERE entry_id = {{id:String}}"
    [before] = await kept.query_all(read, {"id": ANA_ENTRY})
    link = "https://drive.example.com/f/5"
    out = await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(
            org=ORG, namespace=NS, entry_id=ANA_ENTRY, confirm=link, address=link
        )
    )
    assert (out.removed, out.returns, out.address) == (True, suppressions.LET_BACK, "gdrive://f/5")
    [row] = await kept.query_all(read, {"id": ANA_ENTRY})
    assert (row["added_sha256"], row["state"]) == ([], "active")
    unchanged = row.keys() - {"added_sha256", "version"}
    assert {c: row[c] for c in unchanged} == {c: before[c] for c in unchanged}
    at = address_sha256("gdrive://f/5")
    held = await store.entries_erased_whole_at(ORG, NS, at, limit=10)
    assert [r["entry_id"] for r in held] == [BEN_ENTRY]
    # Asked again, the entry no longer keeps the address out.
    with pytest.raises(ValidationError) as again:
        await suppressions.handle_erasure_suppressions_remove(
            ErasureSuppressionsRemoveInput(
                org=ORG, namespace=NS, entry_id=ANA_ENTRY, confirm=link, address=link
            )
        )
    assert again.value.to_detail()["reason"] == "address_not_kept_out"
