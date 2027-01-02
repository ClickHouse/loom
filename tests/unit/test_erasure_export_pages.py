"""`erasure.export` pages through continuations: which sections a scope holds, the cursor
a section's `next` carries, the keyset each section reads by, a continuation answering
its one section as of the first page, and the read receipts each scope holds."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as PydanticError

from server.auth.aliases import TooManySpellings
from server.auth.context import set_current_auth
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.core.key_range import key_json
from server.erasure.api.erasure import ErasureExportInput
from server.erasure.app import handlers as h
from server.erasure.domain import export_pages as ep
from server.erasure.store import exports as store_exports
from server.erasure.store.exports import AUDIT_KEY, MEMORY_KEY, Key, page_cut
from server.insights.app import export_receipts
from server.insights.store.receipts import ReadsScope

ORG = "acme"
AS_OF = datetime(2026, 5, 6, 7, 8, 9, tzinfo=UTC)
PREVIEW = "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
SCOPE = ep.cursor_scope("ops@example.com", ORG, "user_id", "u1", "ops@example.com", 10, True)


# ---- sections and cursors ----


def test_a_person_export_holds_the_per_user_sections_only_when_asked() -> None:
    assert ep.sections_of("user_id", per_user=False) == (*ep.USER_SECTIONS, ep.RECEIPTS)
    assert ep.sections_of("speaker", per_user=False) == (*ep.PERSON_SECTIONS, ep.RECEIPTS)
    assert ep.sections_of("speaker", per_user=True) == ep.EXPORT_SECTIONS


def test_a_cursor_reads_back_under_its_own_scope_alone() -> None:
    cursor = ep.Cursor("memory", {"u": 0, "k": ["a"]}, AS_OF, 1000)
    text = ep.encode(SCOPE, cursor)
    assert ep.decode(text, SCOPE, now=1000, ttl_s=60) == cursor
    for other in (
        ep.cursor_scope("bo@example.com", ORG, "user_id", "u1", "ops@example.com", 10, True),
        ep.cursor_scope("ops@example.com", ORG, "user_id", "u2", "ops@example.com", 10, True),
        ep.cursor_scope("ops@example.com", ORG, "user_id", "u1", "ops@example.com", 11, True),
        ep.cursor_scope("ops@example.com", ORG, "user_id", "u1", "ops@example.com", 10, False),
    ):
        with pytest.raises(ValidationError):
            ep.decode(text, other, now=1000, ttl_s=60)


def test_an_audit_cursors_length_tells_nothing_of_its_row_or_its_binding() -> None:
    """An audit section's position can be a row the caller is not served. Its cursor seals
    to one length whatever the row's namespace and request id, and whatever the requester
    and scope value it is bound to: the scope is sealed as its digest and the position is
    padded to a fixed width. A cursor whose padding covered the binding fails here."""

    def sealed(namespace: str, request_id: str, requester: str, value: str) -> str:
        key = key_json(AUDIT_KEY.of({
            "namespace": namespace, "event_type": "memory.set",
            "ts": AS_OF.replace(tzinfo=None), "request_id": request_id,
        }))  # fmt: skip
        scope = ep.cursor_scope("ops@example.com", ORG, "namespace", value, requester, 10, True)
        return ep.encode(scope, ep.Cursor("audit_log", {"k": key}, AS_OF, 1000))

    lengths = {
        len(sealed(namespace, request_id, requester, value))
        for namespace in ("a", "n" * 128)
        for request_id in ("r", "-" * 64, "x" * 300)
        for requester in ("r", "ops@example.com" * 40)
        for value in ("a", "v" * 500)
    }
    assert len(lengths) == 1


def test_a_cursor_carries_a_long_key_as_utf8_with_no_cap_of_its_own() -> None:
    """A position holds a row's whole key: a long non-ASCII address costs its UTF-8
    bytes, not six a character, and the request takes the cursor whatever its length."""
    key = "doc://" + "議事録" * 700
    cursor = ep.Cursor("knowledge", {"k": ["ns", key, 3]}, AS_OF, 1000, ("ana",))
    text = ep.encode(SCOPE, cursor)
    assert len(text) < 4 * len(key.encode())
    assert ep.decode(text, SCOPE, now=1000, ttl_s=60) == cursor
    sent = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value="u1", requester="ops@example.com",
        cursor=text,
    )  # fmt: skip
    assert sent.cursor == text


def test_the_walks_last_cursor_keeps_a_later_sections_cursor_alive() -> None:
    """A cursor from the first page, sent long after it, lives while the walk's call
    before was recent; a last cursor of another walk or another scope is not issued."""
    first = ep.encode(SCOPE, ep.Cursor("audit_log", {}, AS_OF, 1000))
    recent = ep.encode(SCOPE, ep.Cursor("memory", {}, AS_OF, 1900))
    with pytest.raises(ValidationError) as expired:
        ep.decode(first, SCOPE, now=1950, ttl_s=60)
    assert expired.value.to_detail()["reason"] == "page_expired"
    assert ep.decode(first, SCOPE, now=1950, ttl_s=60, last=recent).section == "audit_log"
    with pytest.raises(ValidationError) as idle:
        ep.decode(first, SCOPE, now=1961, ttl_s=60, last=recent)
    assert idle.value.to_detail()["reason"] == "page_expired"
    later = AS_OF + timedelta(seconds=1)
    other_walk = ep.encode(SCOPE, ep.Cursor("memory", {}, later, 1900))
    other = ep.cursor_scope("ops@example.com", ORG, "user_id", "u2", "ops@example.com", 10, True)
    for last in (other_walk, ep.encode(other, ep.Cursor("memory", {}, AS_OF, 1900))):
        with pytest.raises(ValidationError) as refused:
            ep.decode(first, SCOPE, now=1950, ttl_s=60, last=last)
        assert refused.value.to_detail().get("reason") != "page_expired"
    with pytest.raises(PydanticError, match="last_cursor"):
        ErasureExportInput(
            org=ORG, scope_type="user_id", scope_value="u1", requester="r", last_cursor=recent
        )


def test_a_cursor_past_its_ttl_is_expired_and_one_naming_no_section_not_issued() -> None:
    text = ep.encode(SCOPE, ep.Cursor("memory", {}, AS_OF, 1000))
    with pytest.raises(ValidationError) as expired:
        ep.decode(text, SCOPE, now=1061, ttl_s=60)
    assert expired.value.to_detail()["reason"] == "page_expired"
    forged = ep.encode(SCOPE, ep.Cursor("secrets", {}, AS_OF, 1000))
    with pytest.raises(ValidationError) as refused:
        ep.decode(forged, SCOPE, now=1000, ttl_s=60)
    assert refused.value.to_detail().get("reason") != "page_expired"


# ---- keysets ----


def test_a_key_reads_past_a_position_in_its_own_order() -> None:
    """Column by column, as `key_range` writes every keyset, so the primary index reads
    the position as a range; a cursor's JSON position reads back typed."""
    key = Key((("namespace", "String"), ("chunk_idx", "UInt32")))
    sql, params = key.after(("ns", 4))
    assert sql == (
        " AND (namespace > {a0:String} OR (namespace = {a0:String} AND chunk_idx > {a1:UInt32}))"
    )
    assert params == {"a0": "ns", "a1": 4}
    assert key.after(None) == ("", {})
    assert json.loads(json.dumps(key_json(("ns", 4)))) == ["ns", 4]
    assert key.load(key_json(("ns", 4))) == ("ns", 4)
    audited = ("ns", "memory.set", AS_OF, "r1")
    assert AUDIT_KEY.load(key_json(audited)) == audited
    with pytest.raises(ValueError):
        key.load(["ns"])


def test_a_page_serves_whole_tie_groups() -> None:
    key = Key((("k", "String"),))
    rows = [{"k": k} for k in ("a", "b", "b", "c")]
    # The extra row ties with the page's last: the group goes to the next page.
    assert page_cut(rows[:3], 2, key) == ([{"k": "a"}], ("a",))
    assert page_cut(rows, 3, key) == (rows[:3], ("b",))
    # A group longer than the page, which the read returned whole.
    same = [{"k": "a"}] * 4
    assert page_cut(same, 2, key) == (same, ("a",))
    # The same group with rows after it, as a page filled from several reads holds them:
    # the group alone, the rest left to the next page.
    assert page_cut([*same, {"k": "b"}, {"k": "c"}], 2, key) == (same, ("a",))
    assert page_cut(rows[:2], 2, key) == (rows[:2], None)


# ---- the handler ----


def _memory(n: int) -> dict[str, Any]:
    return {"namespace": "ns", "agent": "a", "user_id": "u1", "session_id": "-",
            "memory_key": f"k{n:02d}", "value": str(n)}  # fmt: skip


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Twenty-five memories of u1, every other section empty; the audit rows kept."""
    state: dict[str, Any] = {"audit": [], "reads": []}
    stored = [_memory(n) for n in range(25)]

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after):
        state["reads"].append((scope_type, scope_value, after))
        rows = [r for r in stored if after is None or MEMORY_KEY.of(r) > tuple(after)]
        return rows[: limit + 1]

    async def _nothing(*_a, **_k):
        return []

    async def _no_turns(*_a, **_k):
        return [], False

    async def _no_receipts(x, after):
        return [], None

    async def _emit(**kw):
        state["audit"].append(kw)
        return "h"

    monkeypatch.setattr(h.pg, "enabled", lambda: False)
    monkeypatch.setattr(store_exports, "export_memory", _mem)
    for name in (
        "export_memory_records",
        "export_knowledge",
        "export_conversation_threads",
        "export_agent_events",
        "export_audit_by_subject_substring",
        "export_audit_namespaces",
    ):
        monkeypatch.setattr(store_exports, name, _nothing)
    monkeypatch.setattr(store_exports, "export_conversations", _no_turns)
    monkeypatch.setattr(h, "_receipts_page", _no_receipts)
    monkeypatch.setattr(h.audit, "emit", _emit)
    set_current_auth(None)
    yield state
    set_current_auth(None)


def _input(**kw: Any) -> ErasureExportInput:
    return ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value="u1", requester="ops@example.com",
        section_limit=10, **kw,
    )  # fmt: skip


async def test_a_continuation_answers_its_one_section_as_of_the_first_page(
    held: dict[str, Any],
) -> None:
    """The first page holds every section; memory names its next call, which answers
    memory alone, as of the first page, until its last page names none."""
    first = await h.handle_erasure_export(_input())
    assert (
        first.memory is not None
        and first.memory_records is not None
        and first.read_receipts is not None
    )
    assert [r["memory_key"] for r in first.memory.rows] == [f"k{n:02d}" for n in range(10)]
    assert first.knowledge is not None and first.knowledge.next is None
    seen = [r["memory_key"] for r in first.memory.rows]
    follow = first.memory.next
    pages = 1
    while follow is not None:
        assert follow.op == "erasure.export"
        page = await h.handle_erasure_export(ErasureExportInput(**follow.arguments))
        assert page.knowledge is None and page.as_of == first.as_of and page.memory is not None
        seen += [r["memory_key"] for r in page.memory.rows]
        follow, pages = page.memory.next, pages + 1
    assert seen == [f"k{n:02d}" for n in range(25)] and pages == 3
    # Every page is audited; a continuation names its section.
    assert [a["subject"].get("section") for a in held["audit"]] == [None, "memory", "memory"]


async def test_memory_records_continuation_pages_through_every_record_once(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `memory_records` section walks its UUID-terminated `RECORD_KEY` through sealed
    cursors, serving every record once across pages."""
    stored = [
        {
            "org": ORG,
            "namespace": "ns",
            "schema_id": "00000000-0000-0000-0000-000000000010",
            "schema_name": "contact" if n < 3 else "decision",
            "memory_key": f"k{n:02d}",
            "memory_id": None,
            "record_id": f"00000000-0000-0000-0000-{n + 1:012d}",
            "identity_agent": "desk",
            "user_id": "u1",
            "session_id": "-",
            "record_json": f'{{"n":{n}}}',
            "status": "active",
            "valid_at": None,
            "valid_to": None,
            "version": 1,
            "created_at": AS_OF.replace(tzinfo=None),
            "updated_at": AS_OF.replace(tzinfo=None),
            "tombstoned_at": None,
            "source_class": "asserted",
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": [],
        }
        for n in range(5)
    ]

    async def _records(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after):
        rows = [r for r in stored if after is None or store_exports.RECORD_KEY.of(r) > tuple(after)]
        return rows[:limit]

    monkeypatch.setattr(store_exports, "export_memory_records", _records)
    first = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG,
            scope_type="user_id",
            scope_value="u1",
            requester="ops@example.com",
            section_limit=2,
        )
    )
    assert first.memory_records is not None and first.memory_records.next is not None
    seen = [r["record_id"] for r in first.memory_records.rows]
    follow = first.memory_records.next
    while follow is not None:
        page = await h.handle_erasure_export(ErasureExportInput(**follow.arguments))
        assert page.memory is None and page.memory_records is not None
        seen += [r["record_id"] for r in page.memory_records.rows]
        follow = page.memory_records.next
    assert seen == [r["record_id"] for r in stored]


async def test_a_cursor_of_another_scope_is_not_issued(held: dict[str, Any]) -> None:
    first = await h.handle_erasure_export(_input())
    assert first.memory is not None and first.memory.next is not None
    cursor = first.memory.next.arguments["cursor"]
    with pytest.raises(ValidationError):
        await h.handle_erasure_export(_input(cursor=cursor, include_tombstoned=False))
    other = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value="u2", requester="ops@example.com",
        section_limit=10, cursor=cursor,
    )  # fmt: skip
    with pytest.raises(ValidationError):
        await h.handle_erasure_export(other)


async def test_a_walk_that_keeps_reading_keeps_its_first_cursors_alive(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cursor the first page issued is expired once the TTL passes, unless the call
    names the cursor of the walk's call before: the TTL then runs from that page."""
    ttl = h.settings.search_page_ttl_s
    clock = {"now": 1000.0}
    monkeypatch.setattr(h.time, "time", lambda: clock["now"])
    first = await h.handle_erasure_export(_input())
    assert first.memory is not None and first.memory.next is not None
    from_first = first.memory.next.arguments
    clock["now"] += ttl - 10
    second = await h.handle_erasure_export(ErasureExportInput(**from_first))
    assert second.memory is not None and second.memory.next is not None
    assert "last_cursor" not in second.memory.next.arguments
    clock["now"] += 20  # past the first page's TTL, within the second's
    with pytest.raises(ValidationError) as expired:
        await h.handle_erasure_export(ErasureExportInput(**from_first))
    assert expired.value.to_detail()["reason"] == "page_expired"
    again = ErasureExportInput(**from_first, last_cursor=second.memory.next.arguments["cursor"])
    page = await h.handle_erasure_export(again)
    assert page.memory is not None and page.as_of == first.as_of


def _person_export() -> h._Export:
    """An org-wide export of a person who is two Loom users."""
    from server.erasure.app.person_export import Person
    from server.erasure.domain.scopes import parse_speaker_scope

    scope = parse_speaker_scope(
        json.dumps(
            {"preview_id": PREVIEW, "namespaces": ["ns"], "identifiers": {"emails": ["a@x"]}}
        )
    )
    person = Person(ORG, scope, ("ns",), (), "org_admin", True, {}, ("u1", "u2"))
    subjects = (("user_id", "u1"), ("user_id", "u2"))
    return h._Export(_input(), store_exports.Shown(), AS_OF.replace(tzinfo=None), subjects, person)


async def test_a_per_user_section_walks_each_user_in_turn_by_their_id(
    held: dict[str, Any],
) -> None:
    """A person's per-user sections read each Loom user id in turn, the position naming
    the user by id: a user's last page hands on to the next user's first."""
    export = _person_export()
    rows, after = await h._user_page(export, "memory", None)
    assert len(rows) == 10 and after == {
        "u": "u1",
        "k": key_json(("ns", "a", "u1", "-", "k09")),
    }
    rows, after = await h._user_page(
        export, "memory", {"u": "u1", "k": ["ns", "a", "u1", "-", "k19"]}
    )
    assert len(rows) == 5 and after == {"u": "u2", "k": []}
    held["reads"].clear()
    rows, after = await h._user_page(export, "memory", after)
    assert held["reads"] == [("user_id", "u2", None)] and after == {
        "u": "u2",
        "k": ["ns", "a", "u1", "-", "k09"],
    }
    with pytest.raises(ValidationError):
        await h._user_page(export, "memory", {"u": "u3", "k": []})


def _audited(n: int, subject: dict[str, Any]) -> dict[str, Any]:
    """An audit row of `ns`, the `n`-th in `AUDIT_KEY` order."""
    return {"namespace": "ns", "event_type": "memory.set", "ts": AS_OF.replace(tzinfo=None),
            "request_id": f"r{n:02d}", "subject": json.dumps(subject, sort_keys=True)}  # fmt: skip


@pytest.fixture
def audited(held: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An audit log the store reads by substring in `AUDIT_KEY` order (`rows`, each read
    kept in `reads` as its position and limit), answered to a caller who is served no row
    marked `labelled`, no `source` and the word `withheld` for a row's `counts`."""
    state: dict[str, Any] = {"rows": [], "reads": []}

    async def _audit(org, needle, *, limit, shown, after, as_of):
        state["reads"].append((after, limit))
        return [
            r
            for r in state["rows"]
            if needle in r["subject"] and (after is None or AUDIT_KEY.of(r) > tuple(after))
        ][:limit]

    def _answered(subject: dict[str, Any]) -> str:
        blank = {"source": ""} if "source" in subject else {}
        word = {"counts": "withheld"} if "counts" in subject else {}
        return json.dumps(subject | blank | word)

    async def _label_served(org, rows):
        return [r for r in rows if not json.loads(r["subject"]).get("labelled")]

    async def _as_answered(org, events, rows, *, notes=True):
        return events, [{**r, "subject": _answered(json.loads(r["subject"]))} for r in rows]

    monkeypatch.setattr(store_exports, "export_audit_by_subject_substring", _audit)
    monkeypatch.setattr(h, "_label_served", _label_served)
    monkeypatch.setattr(h, "_as_answered", _as_answered)
    return state


def _user_export(limit: int, *users: str) -> h._Export:
    """An export of `users`, one user's own or a person's, with pages of `limit` rows."""
    request = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value=users[0], requester="ops@example.com",
        section_limit=limit,
    )  # fmt: skip
    subjects = tuple(("user_id", user) for user in users)
    export = h._Export(request, store_exports.Shown(), AS_OF.replace(tzinfo=None), subjects)
    return export if len(users) == 1 else replace(export, person=_person_export().person)


def _position(n: int) -> dict[str, Any]:
    return {"k": key_json(AUDIT_KEY.of(_audited(n, {})))}


async def test_a_users_audit_page_fills_with_the_rows_whose_answered_subject_names_them(
    audited: dict[str, Any],
) -> None:
    """A user's audit section matches the user id as a substring of a row's stored
    subject, and the caller is answered only a part of some subjects. Fails when the page
    serves a row whose subject, as the caller is answered it, does not hold the id, when
    such a row or one the caller is served nothing of takes a place on the page, or when
    a row is served twice or skipped across the pages."""
    named, elsewhere = {"user_id": "ana"}, {"source": "ana", "user_id": "bo"}
    subjects = [
        named,
        elsewhere,
        {"labelled": True, "user_id": "ana"},
        named,
        {"source": "banana"},
        named,
        named,
        elsewhere,
    ]
    audited["rows"] = [_audited(n, subject) for n, subject in enumerate(subjects)]
    export = _user_export(3, "ana")
    rows, after = await h._user_page(export, "audit_log", None)
    assert [r["request_id"] for r in rows] == ["r00", "r03", "r05"]
    assert all(json.loads(r["subject"]) == named for r in rows)
    assert all(set(r) == set(_audited(0, named)) for r in rows)
    assert after == _position(5)
    rows, after = await h._user_page(export, "audit_log", after)
    assert [r["request_id"] for r in rows] == ["r06"] and after is None


async def test_a_users_audit_page_stops_at_its_scan_bound_and_the_walk_reads_on(
    audited: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page reads as every audit page does (`audit_pages.fill`): first `section_limit`
    rows and one more, then four times as many, at most `SCAN_ROWS_MAX` rows past its own
    size. Fails when a page of rows the caller is answered none of reads past the bound,
    when the page that stops there has no next position, or when the walk does not reach
    the row past them."""
    from server.insights.app import audit_pages

    monkeypatch.setattr(audit_pages, "SCAN_ROWS_MAX", 8)
    audited["rows"] = [
        *(_audited(n, {"source": "ana"}) for n in range(20)),
        _audited(20, {"user_id": "ana"}),
    ]
    export = _user_export(2, "ana")
    rows, after = await h._user_page(export, "audit_log", None)
    # The first read asks 3 rows and the one more that says whether another follows, the
    # next the 6 left of the bound and one more.
    assert rows == [] and after == _position(8)
    assert [limit for _after, limit in audited["reads"]] == [4, 7]
    served, pages = [], 1
    while after is not None:
        audited["reads"].clear()
        rows, after = await h._user_page(export, "audit_log", after)
        served += [r["request_id"] for r in rows]
        pages += 1
        assert len(audited["reads"]) <= 2
    assert served == ["r20"] and pages == 3


async def test_an_audit_page_that_leaves_no_row_out_takes_one_read(
    audited: dict[str, Any],
) -> None:
    """The first read holds the page and the served row after it, so a page with a next
    one and nothing left out reads once. A first read of `section_limit` rows alone fails
    here: it reads again to learn that a served row follows."""
    audited["rows"] = [_audited(n, {"user_id": "ana"}) for n in range(6)]
    rows, after = await h._user_page(_user_export(2, "ana"), "audit_log", None)
    assert [r["request_id"] for r in rows] == ["r00", "r01"] and after == _position(1)
    assert [limit for _after, limit in audited["reads"]] == [4]


async def test_a_persons_audit_row_naming_two_of_their_user_ids_is_served_once(
    audited: dict[str, Any],
) -> None:
    """The audit section matches each user id as a substring of a row's subject as the
    caller is answered it, so a row naming the second id, which holds the first, or
    naming two of them, matches two reads: the later read leaves out what names an
    earlier id. Fails when a row is served under two ids or under none, or when a row
    that holds an earlier id only in a part the caller is not answered is served under
    that id, or left out under the id the caller is answered."""
    subjects = [
        {"user_id": "ana"},
        {"user_id": "ana.ruiz"},
        {"from": "ana", "to": "bo.li"},
        {"source": "ana", "user_id": "bo.li"},
    ]
    audited["rows"] = [_audited(n, subject) for n, subject in enumerate(subjects)]
    export = _user_export(10, "ana", "ana.ruiz", "bo.li")
    under = [
        [r["request_id"] for r in (await h._user_rows(export, "audit_log", i, None))[0]]
        for i in range(3)
    ]
    assert under == [["r00", "r01", "r02"], [], ["r03"]]
    served, after = [], None
    while True:
        rows, after = await h._user_page(export, "audit_log", after)
        served += [r["request_id"] for r in rows]
        if after is None:
            break
    assert served == ["r00", "r01", "r02", "r03"]


async def test_a_word_only_the_answer_holds_gives_a_persons_audit_row_to_no_other_id(
    audited: dict[str, Any],
) -> None:
    """An answer puts words of its own in a subject, `withheld` for the counts of a source
    the caller does not read, and a user id can be a part of such a word. Fails when a
    row is left out under the id its stored subject names because its answered subject
    holds an earlier id of the person that the stored one does not."""
    subjects = [{"counts": 3, "user_id": "bo.li"}, {"user_id": "held"}]
    audited["rows"] = [_audited(n, subject) for n, subject in enumerate(subjects)]
    export = _user_export(10, "held", "bo.li")
    under = [
        [r["request_id"] for r in (await h._user_rows(export, "audit_log", i, None))[0]]
        for i in range(2)
    ]
    assert under == [["r01"], ["r00"]]


async def test_a_word_only_the_answer_holds_gives_a_row_to_no_id_of_a_name_it_leaves_out(
    audited: dict[str, Any],
) -> None:
    """Fails when a row is served under a user id that its stored subject holds only in a
    name the caller is not answered, because a word the answer put in the subject
    (`withheld`) holds the id too."""
    subjects = [{"counts": 3, "source": "the-held-vault"}, {"user_id": "held"}]
    audited["rows"] = [_audited(n, subject) for n, subject in enumerate(subjects)]
    rows, _ = await h._user_rows(_user_export(10, "held"), "audit_log", 0, None)
    assert [r["request_id"] for r in rows] == ["r01"]


async def test_a_scopes_own_section_names_no_user(held: dict[str, Any]) -> None:
    export = h._Export(
        _input(), store_exports.Shown(), AS_OF.replace(tzinfo=None), (("user_id", "u1"),)
    )
    rows, after = await h._user_page(export, "memory", None)
    assert len(rows) == 10 and after == {"k": ["ns", "a", "u1", "-", "k09"]}


# ---- read receipts ----


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "expected"),
    [
        ("namespace", "sales", {"namespace": "sales", "namespaces": None, "people": None}),
        (
            "namespace_list",
            json.dumps(["sales", "support"]),
            {"namespace": None, "namespaces": ["sales", "support"], "people": None},
        ),
        ("user_id", "Ana", {"namespace": None, "namespaces": None, "people": ["ana", "u-ana"]}),
    ],
)
async def test_each_scope_reads_its_own_receipts(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, expected: dict
) -> None:
    asked: list[dict[str, Any]] = []

    async def _page(org, **kw):
        asked.append(kw)
        return [], None

    async def _spellings(org, user):
        return ["ana", "u-ana"]  # the user's spellings, lower-cased as the list is

    monkeypatch.setattr(h.export_receipts, "export_page", _page)
    monkeypatch.setattr(h, "folded_spellings", _spellings)
    export = ErasureExportInput(
        org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    x = h._Export(export, store_exports.Shown(), AS_OF.replace(tzinfo=None), ())
    await h._receipts_page(x, None)
    [kw] = asked
    assert {k: kw[k] for k in expected} == expected and kw["as_of"] == AS_OF


# The export's own receipts page, which the `held` fixture replaces.
_RECEIPTS_PAGE = h._receipts_page


async def _past_the_spellings_read(org: str, user: str) -> list[str]:
    raise TooManySpellings


async def test_a_user_id_past_the_spellings_read_refuses_the_export_before_any_section(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`erasure.export` of a user id that more pairs of handle and address name than the
    spellings read takes answers 409 `too_many_spellings` with what to do next. The
    receipts are the first section read, so no other section's rows are read, no high row
    is audited as read and no `erasure.exported` row is written."""
    monkeypatch.setattr(h, "_receipts_page", _RECEIPTS_PAGE)
    monkeypatch.setattr(h, "folded_spellings", _past_the_spellings_read)
    with pytest.raises(PreconditionFailedError) as e:
        await h.handle_erasure_export(_input())
    assert e.value.extra["reason"] == "too_many_spellings"
    assert "`loom claim-release`" in e.value.message
    assert "nothing is read or recorded" in e.value.message
    assert held["reads"] == [] and held["audit"] == []


async def test_past_the_spellings_read_a_receipts_page_is_refused_and_another_sections_served(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk whose first page was served while the spellings read took every pair of its
    user id, continued once more pairs name the id than that read takes. Fails when the
    continuation of the read receipts answers anything but 409 `too_many_spellings`, or
    writes an `erasure.exported` row, or when the continuation of another section, which
    reads its rows under the user id alone, is refused or left unaudited."""

    async def _one_receipt(export: h._Export, after: Any) -> tuple[list[dict[str, Any]], Any]:
        return [{"reader": "ops", "read_at": "2026-01-01T00:00:00"}], {"k": ["r1"]}

    monkeypatch.setattr(h, "_receipts_page", _one_receipt)
    first = await h.handle_erasure_export(_input())
    assert first.memory is not None and first.memory.next is not None
    assert first.read_receipts is not None and first.read_receipts.next is not None
    monkeypatch.setattr(h, "_receipts_page", _RECEIPTS_PAGE)
    monkeypatch.setattr(h, "folded_spellings", _past_the_spellings_read)
    with pytest.raises(PreconditionFailedError) as e:
        await h.handle_erasure_export(ErasureExportInput(**first.read_receipts.next.arguments))
    assert e.value.extra["reason"] == "too_many_spellings"
    assert len(held["audit"]) == 1 and len(held["reads"]) == 1  # the first page's alone
    page = await h.handle_erasure_export(ErasureExportInput(**first.memory.next.arguments))
    assert page.memory is not None and page.read_receipts is None
    assert [r["memory_key"] for r in page.memory.rows] == [f"k{n:02d}" for n in range(10, 20)]
    assert [a["subject"].get("section") for a in held["audit"]] == [None, "memory"]


async def test_a_persons_receipts_refuse_a_loom_user_past_the_spellings_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipts of a person who is a Loom user answer the same 409 for a user id of
    theirs past the read."""
    monkeypatch.setattr(h.person_export, "folded_spellings", _past_the_spellings_read)
    scope = {"preview_id": PREVIEW, "namespaces": ["ns"], "identifiers": {"emails": ["a@x"]}}
    request = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=json.dumps(scope), requester="ops@example.com"
    )
    with pytest.raises(PreconditionFailedError) as e:
        await h._receipts_page(replace(_person_export(), request=request), None)
    assert e.value.extra["reason"] == "too_many_spellings"


async def test_a_persons_receipts_answer_503_to_a_requester_who_is_not_org_wide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the receipts of a person who is a Loom user past the spellings read
    answer a requester without the org-wide role anything but the retryable 503, whose
    text names no bound and no account: that requester's export names no user id of the
    person."""
    monkeypatch.setattr(h.person_export, "folded_spellings", _past_the_spellings_read)
    scope = {"preview_id": PREVIEW, "namespaces": ["ns"], "identifiers": {"emails": ["a@x"]}}
    request = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=json.dumps(scope), requester="ops@example.com"
    )
    export = _person_export()
    assert export.person is not None
    person = replace(export.person, view="namespace_admin", org_wide=False)
    assert person.user_ids == () and person.loom_users == ("u1", "u2")
    with pytest.raises(OverloadedError) as e:
        await h._receipts_page(replace(export, request=request, person=person), None)
    detail = e.value.to_detail()
    assert detail["retry_after_s"] == 2 and "reason" not in detail
    assert "pairs" not in e.value.message and "claim-release" not in e.value.message


async def test_a_receipts_page_reads_the_callers_receipts_narrowed_and_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's receipt scope is narrowed by the names and the person's spellings,
    within the receipt retention before `as_of`; the position it hands out reads back as
    the store's key."""
    sent: list[tuple[str, dict[str, Any]]] = []
    row = {
        "store": "ordinary", "ts": datetime(2026, 5, 1, 1, 2, 3), "receipt_id": "r1",
        "request_id": "q", "operation": "memory.get", "namespace": "sales", "kind": "memory",
        "item_key": "k", "version": 1, "content_sha256": "", "chunk_idx": 0, "source_id": "",
        "leg": "", "credential_mode": "", "op_digest": "", "rows": 1, "bytes": 2,
        "actor": "ana", "bot": "", "person": "", "audience": [], "agent": "a",
        "user_id": "ana", "session_id": "-", "run_id": "", "token_id": "", "consumer": "",
    }  # fmt: skip

    class _CH:
        async def query_all(self, sql, params=None, **_k):
            sent.append((sql, dict(params or {})))
            return [row, {**row, "item_key": "z"}]

    async def _scope(org, namespace):
        return ReadsScope(" AND namespace != {hidden:String}", {"hidden": "vault"})

    monkeypatch.setattr(export_receipts, "reads_scope", _scope)
    monkeypatch.setattr(export_receipts.ch, "get_client", lambda: _CH())
    rows, after = await export_receipts.export_page(
        ORG, namespaces=["sales"], people=["ana"], as_of=AS_OF, after=None, limit=2
    )
    assert [r["item_key"] for r in rows] == ["k", "z"]
    assert after == {"s": "ordinary", "k": ["sales", "memory", "z", "2026-05-01T01:02:03"]}
    sql, params = sent[0]
    assert "namespace != {hidden:String}" in sql and "namespace IN {export_ns:Array(String)}" in sql
    assert params["export_ns"] == ["sales"] and params["f_person"] == ["ana"]
    assert params["hi"] == AS_OF and params["lo"] == AS_OF - timedelta(
        days=export_receipts.settings.retention_read_receipts_days
    )
    await export_receipts.export_page(ORG, as_of=AS_OF, after=after, limit=2)
    resumed = sent[1][1]
    assert (resumed["a2"], resumed["a3"]) == ("z", datetime(2026, 5, 1, 1, 2, 3))


async def test_a_namespace_the_caller_cannot_read_has_no_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _unread(org, namespace):
        return None

    monkeypatch.setattr(export_receipts, "reads_scope", _unread)
    got = await export_receipts.export_page(
        ORG, namespace="vault", as_of=AS_OF, after=None, limit=5
    )
    assert got == ([], None)
