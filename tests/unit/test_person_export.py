"""`erasure.export` of a person from a preview (`server.erasure.app.person_export`): who
the export is for, what each section reads from the preview record, and a page's
position. The record, the document store and the directory are fakes."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import PreconditionFailedError, ValidationError
from server.erasure.app import person_export as pe
from server.erasure.app import speaker_added
from server.erasure.domain.scope_sentences import (
    EXPORT_OUTSIDE_SENTENCE,
    SCOPE_SENTENCES,
    USER_ERASURE_SENTENCE,
)
from server.erasure.domain.speaker_match import ClearPerson, turn_sha256
from server.erasure.store import speaker_items
from server.knowledge.domain.discussion import Turn
from server.operations.base import Role

ORG = "acme"
PREVIEW = "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
SAID = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


def _scope(**extra: Any) -> str:
    return json.dumps(
        {
            "preview_id": PREVIEW,
            "namespaces": ["sales", "support"],
            "identifiers": {"emails": ["Ana@example.com"], "slack_user_ids": ["U01ANA"]},
            **extra,
        }
    )


def _auth(*roles: Role, namespaces: tuple[str, ...] = ("*",)) -> AuthInfo:
    return AuthInfo(
        subject="ops@example.com",
        org=ORG,
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
    )


class Record:
    """A preview record: (kind, namespace) -> {key: value}, marked namespaces apart."""

    def __init__(self, marked: set[str]) -> None:
        self.marked = marked
        self.rows: dict[tuple[str, str], dict[str, str]] = {}
        self.marker_reads = 0
        # The person row: the identifiers the preview was asked for, hashed.
        self.person: speaker_added.PersonRecord | None = speaker_added.PersonRecord(
            at=SAID,
            digest="",
            person=speaker_added.hashed_person(
                ORG, ClearPerson.of(["Ana@example.com"], ["U01ANA"], ["Ana"])
            ),
            forms={},
            parts={},
        )

    async def person_record(self, org, preview_id, *, younger_than):
        assert younger_than == speaker_items.PREVIEW_COPYABLE
        return self.person

    def put(self, kind: str, ns: str, key: str, value: dict[str, Any]) -> None:
        self.rows.setdefault((kind, ns), {})[key] = json.dumps(value)

    async def page(self, org, preview_id, kind, ns, after, limit, **_k):
        assert (org, preview_id) == (ORG, PREVIEW)
        rows = sorted(self.rows.get((kind, ns), {}).items())
        return [(kind, ns, k, v) for k, v in rows if after is None or k > after][:limit]

    async def markers(self, org, preview_id, namespaces, *, younger_than, **_k):
        assert younger_than == speaker_items.PREVIEW_COPYABLE
        self.marker_reads += 1
        return set(namespaces) & self.marked

    async def holders(self, org, preview_id, kind, keys, **_k):
        out: dict[str, set[str]] = {}
        for (k, ns), rows in self.rows.items():
            for key in rows:
                if k == kind and key in keys:
                    out.setdefault(key, set()).add(ns)
        return out


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> Record:
    rec = Record({"sales", "support"})
    monkeypatch.setattr(speaker_items, "preview_page", rec.page)
    monkeypatch.setattr(speaker_items, "preview_markers", rec.markers)
    monkeypatch.setattr(speaker_items, "preview_holders", rec.holders)

    async def _authorized(org, namespaces, caller):
        return None

    async def _loom(org, email):
        return email == "Ana@example.com"

    async def _canonical(org, email):
        return "ana"  # the login handle a verified email ties the address to

    async def _spellings(org, user):
        return [user, "Ana@example.com", "U-ANA"]

    monkeypatch.setattr(pe.speaker_preview, "authorized_namespaces", _authorized)
    monkeypatch.setattr(pe.speaker_added, "person_record", rec.person_record)
    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _loom)
    monkeypatch.setattr(pe.aliases, "canonical_subject", _canonical)
    monkeypatch.setattr(pe.aliases, "spellings", _spellings)
    return rec


async def _person(scope: str, caller: AuthInfo | None) -> pe.Person:
    """The export's person as a first page reads it, its Loom user ids resolved."""
    p = await pe.person(ORG, scope, caller)
    return replace(p, loom_users=await pe.loom_users(ORG, p.scope))


async def test_a_record_holding_none_of_the_namespaces_refuses_the_export_as_stale(
    record: Record,
) -> None:
    record.marked = set()
    with pytest.raises(PreconditionFailedError) as refused:
        await pe.person(ORG, _scope(), None)
    assert refused.value.to_detail()["reason"] == "preview_stale"


async def test_a_record_with_no_person_row_refuses_the_export_as_stale(record: Record) -> None:
    record.person = None
    with pytest.raises(PreconditionFailedError) as refused:
        await pe.person(ORG, _scope(), None)
    assert refused.value.to_detail()["reason"] == "preview_stale"


@pytest.mark.parametrize(
    "identifiers",
    [
        {"emails": ["bo@example.com"]},
        {"emails": ["Ana@example.com"], "slack_user_ids": ["U02BO"]},
        {"emails": ["Ana@example.com"], "speaker_names": ["Bo"]},
    ],
)
async def test_a_request_naming_someone_the_preview_was_not_asked_for_is_refused(
    record: Record, identifiers: dict[str, list[str]]
) -> None:
    """A saved preview file edited to another identifier exports nothing of them."""
    with pytest.raises(ValidationError) as refused:
        await pe.person(ORG, _scope(identifiers=identifiers), None)
    assert refused.value.to_detail()["reason"] == "preview_mismatch"


async def test_the_person_reads_by_the_namespaces_the_record_still_holds(record: Record) -> None:
    """A namespace the record no longer holds is unchecked, read in one statement; the
    per-user subjects are the person's Loom user ids, as their rows are filed, for an
    org-wide requester alone."""
    record.marked = {"support"}
    org_admin = await _person(_scope(), _auth(Role.ORG_ADMIN))
    assert (org_admin.namespaces, org_admin.unchecked) == (("support",), ("sales",))
    assert record.marker_reads == 1
    assert org_admin.view == "org_admin" and org_admin.user_ids == ("ana",)
    admin = await _person(
        _scope(namespaces=["support"]), _auth(Role.ADMIN, namespaces=("support",))
    )
    assert admin.view == "namespace_admin" and admin.user_ids == ()
    assert admin.loom_users == ("ana",)
    platform = await pe.person(ORG, _scope(), None)
    assert platform.view == "platform_admin" and platform.org_wide
    assert platform.loom_users == ()  # resolved by the first page alone


async def test_the_first_page_fields_name_the_view_and_what_the_export_leaves_out(
    record: Record,
) -> None:
    p = await pe.person(ORG, _scope(), _auth(Role.ADMIN, namespaces=("sales", "support")))
    fields = pe.fields(p, [])
    assert fields["scope_sentence"] == (
        f"{SCOPE_SENTENCES['namespace_admin']} {EXPORT_OUTSIDE_SENTENCE}"
    )
    assert fields["user_erasure_sentence"] == USER_ERASURE_SENTENCE
    assert fields["scope"].namespaces == ["sales", "support"] and fields["scope"].user_ids == []


async def test_receipts_name_the_person_by_every_identifier_lower_cased(record: Record) -> None:
    p = await _person(_scope(), None)
    assert await pe.receipt_people(p) == [
        "ana",
        "ana@example.com",
        "u-ana",
        "unmapped:ana@example.com",
        "unmapped:u01ana",
    ]


def _turn(n: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(
        turn_id=n,
        speaker=speaker,
        speaker_ref=-1,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=SAID,
        char_start=start,
        char_end=end,
        permalink="",
        asr_confidence=None,
    )


def _doc(uri: str, text: str, turns: list[Turn]) -> Any:
    return SimpleNamespace(
        source_uri=uri,
        row=SimpleNamespace(title=f"title {uri}", revision=3),
        text=text,
        turn_map=SimpleNamespace(turns=tuple(turns)),
        source_name="chat",
        item_type="thread",
        item_time=SAID,
    )


async def test_items_hold_only_the_passages_the_record_lists_as_the_request_narrows_them(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document's turns are served when their hash is the record's, from the current
    text, and only under a label the request keeps; a document narrowed to nothing is
    left out, and one the store no longer holds too."""
    text = "Ana: renew the plan\nBo: fine\nAna: call Friday\n"
    turns = [_turn(1, "Ana", 0, 19), _turn(2, "Bo", 20, 28), _turn(3, "Ana", 29, 45)]
    listed = [turn_sha256("Ana", "renew the plan"), turn_sha256("Ana", "call Friday")]
    for uri in ("doc-a", "doc-b", "doc-gone"):
        record.put(
            speaker_items.PREVIEW_DOC, "sales", uri, {"turns": [{"hash": h} for h in listed]}
        )
    loads: list[list[str]] = []

    async def _load(org, ns, uris):
        loads.append(list(uris))
        return {u: _doc(u, text, turns) for u in uris if u != "doc-gone"}

    async def _no_deleted(org, ns, uris):
        return {}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    monkeypatch.setattr(pe.docs, "load_deleted", _no_deleted)
    p = await pe.person(ORG, _scope(selection={"sales": {"doc-b": []}}), None)
    rows, after = await pe.page(p, "items", None, 10)
    assert after is None and loads == [["doc-a", "doc-gone"]]
    [item] = rows
    assert item["source_uri"] == "doc-a" and item["revision"] == 3
    assert [x["text"] for x in item["passages"]] == ["renew the plan", "call Friday"]


async def test_a_section_pages_through_the_record_in_namespace_and_key_order(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page ends at `limit` record rows and names the last one; the next page starts
    after it, crossing into the next namespace."""
    for ns, uri in (("sales", "a"), ("sales", "b"), ("support", "c")):
        record.put(speaker_items.PREVIEW_DOC, ns, uri, {"turns": []})

    async def _load(org, ns, uris):
        return {u: _doc(u, "", []) for u in uris}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    p = await pe.person(ORG, _scope(), None)
    first, after = await pe.page(p, "items", None, 2)
    assert [r["source_uri"] for r in first] == ["a", "b"] and after == {"ns": "sales", "key": "b"}
    second, after = await pe.page(p, "items", after, 2)
    assert [r["source_uri"] for r in second] == ["c"] and after is None


async def test_a_derived_row_found_in_two_namespaces_is_served_once(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row recorded under both exported namespaces is served under the first; a
    decision goes to `decisions` alone, and a row whose namespace the requester does not
    administer is left out."""
    quoted = {"kind": "memory", "basis": "quotes", "namespace": "sales"}
    record.put(speaker_items.PREVIEW_DERIVED, "sales", "m|1", quoted)
    record.put(speaker_items.PREVIEW_DERIVED, "support", "m|1", quoted)
    outside = {"kind": "memory", "basis": "names", "namespace": "vault"}
    record.put(speaker_items.PREVIEW_DERIVED, "support", "m|2", outside)
    decision = {"kind": "decision", "basis": "quotes", "source_keys": ["k"]}
    record.put(speaker_items.PREVIEW_DERIVED, "support", "d|1", decision)
    served: list[list[str]] = []

    async def _rows(p, reached, *_shadows):
        served.append([key for _i, key, _v in reached])
        return [(i, {"key": key}) for i, key, _v in reached]

    async def _admin(org, ns, role):
        return ns != "vault"

    monkeypatch.setattr(pe, "_derived_rows", _rows)
    monkeypatch.setattr(pe, "_decision_rows", _rows)
    monkeypatch.setattr(pe, "key_of", lambda key: ("support",))
    monkeypatch.setattr(pe.authz, "row_in_scope", _admin)
    p = await pe.person(ORG, _scope(), _auth(Role.ORG_ADMIN))
    rows, after = await pe.page(p, "derived_rows", None, 10)
    assert after is None and served == [["m|1"]]
    rows, _ = await pe.page(p, "decisions", None, 10)
    assert served[-1] == ["d|1"]


async def test_added_rows_leave_out_what_the_request_left_out_and_what_the_selection_covers(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the request leaves out, or one the selection covers, takes no place on the
    page: the page fills from the rows past them, and its position is the last row it
    served."""
    recorded = [
        ("sales", "k1", {"label": ""}),
        ("sales", "k2", {"label": "covered_by_selection"}),
        ("support", "k3", {"label": ""}),
        ("support", "k4", {"label": ""}),
        ("support", "k5", {"label": ""}),
    ]

    async def _recorded(org, preview_id, after, limit):
        return [r for r in recorded if after is None or r[:2] > after][:limit]

    kept: list[list[tuple[str, str]]] = []

    async def _exported(org, rows, forms):
        kept.append([(ns, key) for ns, key, _v in rows])
        return [{"namespace": ns, "key": key, "added": True} for ns, key, _v in rows]

    monkeypatch.setattr(pe.speaker_added, "recorded_page", _recorded)
    monkeypatch.setattr(pe.speaker_added, "exported", _exported)
    p = await pe.person(ORG, _scope(added_left_out=["support/k3"]), None)
    rows, after = await pe.page(p, "added_rows", None, 2)
    assert [r["key"] for r in rows] == ["k1", "k4"] and after == {"ns": "support", "key": "k4"}
    rows, after = await pe.page(p, "added_rows", after, 2)
    assert [r["key"] for r in rows] == ["k5"] and after is None


async def test_a_page_of_items_ends_at_the_byte_budget_holding_passages_alone(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents are loaded a few at a time and only their passages kept; a page ends at
    the item whose passages pass the byte budget, the next page starting after it."""
    text = "Ana: twelve bytes\n"
    turns = [_turn(1, "Ana", 0, 17)]
    listed = [{"hash": turn_sha256("Ana", "twelve bytes")}]
    uris = [f"doc-{n:02d}" for n in range(30)]
    for uri in uris:
        record.put(speaker_items.PREVIEW_DOC, "sales", uri, {"turns": listed})
    loads: list[int] = []

    async def _load(org, ns, wanted):
        loads.append(len(wanted))
        return {u: _doc(u, text, turns) for u in wanted}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    monkeypatch.setattr(pe.settings, "erasure_export_conversation_max_bytes", 30)
    p = await pe.person(ORG, _scope(), None)
    rows, after = await pe.page(p, "items", None, 100)
    # 12 bytes an item: the third crosses 30 and ends the page.
    assert [r["source_uri"] for r in rows] == uris[:3]
    assert after == {"ns": "sales", "key": "doc-02"}
    assert loads == [pe.LOAD_PAGE]
    monkeypatch.setattr(pe.settings, "erasure_export_conversation_max_bytes", 1 << 20)
    rows, after = await pe.page(p, "items", after, 100)
    assert [r["source_uri"] for r in rows] == uris[3:] and after is None


async def test_a_person_export_answers_the_person_sections_and_records_no_identifier(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page holds the person's sections, the per-user sections for an org-wide
    requester alone, and the person's fields; its audit row keeps the identifiers as
    hashes. A namespace admin's export holds no per-user section."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    read: list[str] = []
    audited: list[dict[str, Any]] = []

    async def _section(x, section, after):
        read.append(section)
        return [], None

    async def _shown(input, auth, *, users):
        return h.erasure_exports.Shown()

    async def _emit(**kw):
        audited.append(kw)
        return "h"

    async def _no_ids(p):
        return []

    async def _no_user(org, email):
        return False

    monkeypatch.setattr(h, "_section_page", _section)
    monkeypatch.setattr(h, "_export_shown", _shown)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    export = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
    )
    try:
        set_current_auth(_auth(Role.ORG_ADMIN))
        out = await h.handle_erasure_export(export)
        assert read == list(h.export_pages.EXPORT_SECTIONS)
        assert out.scope is not None and out.scope.user_ids == ["ana"]
        assert out.scope_sentence and out.user_erasure_sentence == USER_ERASURE_SENTENCE
        [row] = audited
        assert "ana@example.com" not in json.dumps(row["subject"]).lower()
        assert json.loads(row["subject"]["scope_value"])["preview_id"] == PREVIEW
        read.clear()
        set_current_auth(_auth(Role.ADMIN, namespaces=("sales", "support")))
        out = await h.handle_erasure_export(export)
        assert read == [*h.export_pages.PERSON_SECTIONS, h.export_pages.RECEIPTS]
        assert out.memory is None and out.scope is not None and out.scope.user_ids == []
        # An org admin's export of a person who is no Loom user holds no per-user section.
        read.clear()
        monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _no_user)
        set_current_auth(_auth(Role.ORG_ADMIN))
        out = await h.handle_erasure_export(export)
        assert read == [*h.export_pages.PERSON_SECTIONS, h.export_pages.RECEIPTS]
        assert out.memory is None and out.scope is not None and out.scope.user_ids == []
    finally:
        set_current_auth(None)


async def test_a_continuation_reads_the_loom_user_ids_its_cursor_carries(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who is a Loom user is read on the first page alone: a continuation reads the ids
    its cursor carries, and pages a per-user section by the user id it stopped in."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    asked: list[str] = []
    positions: list[Any] = []

    async def _loom(org, email):
        asked.append(email)
        return True

    async def _user_page(export, section, after):
        positions.append((export.subjects, after))
        return [{"k": 1}], {"u": export.subjects[0][1], "k": ["x"]}

    async def _section(export, section, after):
        if section == "memory":
            return await _user_page(export, section, after)
        return [], None

    async def _shown(input, auth, *, users):
        return h.erasure_exports.Shown()

    async def _emit(**kw):
        return "h"

    async def _no_ids(p):
        return []

    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _loom)
    monkeypatch.setattr(h, "_section_page", _section)
    monkeypatch.setattr(h, "_export_shown", _shown)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    export = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
    )
    try:
        set_current_auth(_auth(Role.ORG_ADMIN))
        first = await h.handle_erasure_export(export)
        assert first.memory is not None and first.memory.next is not None
        assert asked == ["Ana@example.com"]
        page = await h.handle_erasure_export(ErasureExportInput(**first.memory.next.arguments))
        assert asked == ["Ana@example.com"] and page.memory is not None
        assert positions[-1] == ((("user_id", "ana"),), {"u": "ana", "k": ["x"]})
    finally:
        set_current_auth(None)


def test_a_person_export_takes_the_request_form_with_its_preview() -> None:
    from pydantic import ValidationError

    from server.erasure.api.erasure import ErasureExportInput

    for scope_value in (json.dumps({"namespaces": ["sales"]}), "not json"):
        with pytest.raises(ValidationError, match="speaker scope_value"):
            ErasureExportInput(
                org=ORG, scope_type="speaker", scope_value=scope_value, requester="ops@x"
            )
