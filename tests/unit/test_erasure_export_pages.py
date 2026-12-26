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

from server.auth.context import set_current_auth
from server.core.errors import ValidationError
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
    user = (*ep.USER_SECTIONS, ep.RECEIPTS)
    assert ep.sections_of("user_id", per_user=False, held=False) == user
    assert ep.sections_of("speaker", per_user=False, held=True) == (
        *ep.PERSON_SECTIONS,
        ep.RECEIPTS,
    )
    assert ep.sections_of("speaker", per_user=True, held=True) == ep.EXPORT_SECTIONS


def test_the_held_writes_end_the_per_user_sections_when_held() -> None:
    assert ep.sections_of("namespace", per_user=False, held=True) == (
        *ep.USER_SECTIONS,
        ep.HELD,
        ep.RECEIPTS,
    )
    assert ep.HELD not in ep.sections_of("speaker", per_user=True, held=False)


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


def test_a_cursor_carries_a_long_key_as_utf8_with_no_cap_of_its_own() -> None:
    """A position holds the last row's whole key: a long non-ASCII address costs its UTF-8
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
    assert first.memory is not None and first.read_receipts is not None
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


async def test_a_persons_audit_row_naming_two_of_their_user_ids_is_served_once(
    held: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit section matches each user id as a substring of a row's subject, so a row
    naming the second id, which holds the first, or naming both, matches both reads: the
    second read leaves out what names the first."""
    subjects = ['{"user_id":"ana"}', '{"user_id":"ana.ruiz"}', '{"from":"ana","to":"bo"}']
    stored = [
        {"namespace": "ns", "event_type": "memory.set", "ts": AS_OF, "request_id": f"r{i}",
         "subject": subject} for i, subject in enumerate(subjects)
    ]  # fmt: skip

    async def _audit(org, needle, *, limit, shown, after, as_of, earlier):
        return [
            r
            for r in stored
            if needle in r["subject"] and not any(e in r["subject"] for e in earlier)
        ][: limit + 1]

    async def _as_read(org, events, audited):
        return events, audited

    monkeypatch.setattr(store_exports, "export_audit_by_subject_substring", _audit)
    monkeypatch.setattr(h, "_as_the_caller_reads", _as_read)
    export = _person_export()
    export = replace(export, subjects=(("user_id", "ana"), ("user_id", "ana.ruiz")))
    served, after = [], None
    while True:
        rows, after = await h._user_page(export, "audit_log", after)
        served += [r["request_id"] for r in rows]
        if after is None:
            break
    assert sorted(served) == ["r0", "r1", "r2"]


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
        return [user, "U-ANA"]

    monkeypatch.setattr(h.export_receipts, "export_page", _page)
    monkeypatch.setattr(h.aliases, "spellings", _spellings)
    export = ErasureExportInput(
        org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    x = h._Export(export, store_exports.Shown(), AS_OF.replace(tzinfo=None), ())
    await h._receipts_page(x, None)
    [kw] = asked
    assert {k: kw[k] for k in expected} == expected and kw["as_of"] == AS_OF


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
