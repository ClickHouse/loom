"""What a pack's rows may hold: each section keeps the fields its allowlist names and no
other, no allowlist names a hash, a secret or a content field, the allowlists follow the
models the reads answer, and the manifest's key history holds public keys only."""

from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureStatusOutput
from server.insights.api.models_audit import AuditListRow
from server.insights.api.models_reads import ReceiptRow
from server.insights.app import audit as audit_app
from server.insights.app import compliance_sections as sections
from server.insights.store.audit import AuditRow
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import capture, pack_bytes, plan_of

# A name that could carry a hash, a secret or content. `title` and `token` are anchored:
# `titles_rewritten` and `titles_kept` are counts and `token_id` names a token, not its
# value.
LEAKY = re.compile(
    r"(?i)(row_hash|_sha256$|digest|hash$|secret|password|token$|credential_enc|content$"
    r"|body|text$|note$|^value$|(^|_)title(_|$))"
)
WINDOW = sections.Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))


@pytest.mark.parametrize("section", sorted(sections.ALLOWLIST))
def test_no_allowlist_names_a_hash_a_secret_or_content(section: str) -> None:
    assert sorted(n for n in sections.ALLOWLIST[section] if LEAKY.search(n)) == []


def test_the_pattern_catches_what_it_is_for() -> None:
    for name in ("row_hash", "content_sha256", "op_digest", "token", "title", "body", "value"):
        assert LEAKY.search(name), name
    for name in ("titles_kept", "token_id", "subject", "receipts"):
        assert not LEAKY.search(name), name


def test_the_allowlists_follow_the_models() -> None:
    assert sections.ALLOWLIST["reads"] == frozenset(ReceiptRow.model_fields) - {
        "content_sha256",
        "op_digest",
    }
    assert sections.READS_DROPPED <= frozenset(ReceiptRow.model_fields)
    assert sections.ALLOWLIST["erasures"] == (
        frozenset(ErasureStatusOutput.model_fields) - sections.ERASURE_DROPPED
    )
    assert sections.ALLOWLIST["audit"] == frozenset(AuditListRow.model_fields) - {"row_hash"}


def test_a_dropped_field_never_reaches_a_line() -> None:
    receipt = {"receipt_id": "r1", "content_sha256": "ab" * 32, "op_digest": "cd" * 32}
    assert sections.project("reads", receipt) == {"receipt_id": "r1"}
    hashed = {name: "x" for name in sections.ERASURE_DROPPED}
    assert sections.project("erasures", {"erasure_id": "e1", **hashed}) == {"erasure_id": "e1"}


def test_a_nested_row_keeps_its_own_allowlist_and_a_count_map_its_counts() -> None:
    status = {
        "erasure_id": "e1",
        "waiting_on_holds": [{"hold_id": "h1", "namespace": "team", "reason": "litigation"}],
        "residue": {"loom.memories": 0, "note": "kept"},
        "census": None,
        "unknown_map": {"a": 1},
    }
    assert sections.project("erasures", status) == {
        "erasure_id": "e1",
        "waiting_on_holds": [{"hold_id": "h1", "namespace": "team"}],
        "residue": {"loom.memories": 0},
        "census": None,
    }


def _audit_row(ts: datetime, request_id: str) -> AuditRow:
    return AuditRow(
        ts=ts,
        event_type="memory.set",
        org="acme",
        namespace="team",
        actor="human:ana@example.com",
        subject='{"key":"k1"}',
        request_id=request_id,
        row_hash="ab" * 32,
    )


async def test_the_audit_reader_reads_each_month_newest_first_under_one_scope(
    monkeypatch,
) -> None:
    """`audit.list`'s org-wide pages, a calendar month at a time, newest month first: each
    statement bounded to its month, a month's next page read after its keyset, the scope
    resolved once, and every row allowlisted."""
    stored = [
        _audit_row(datetime(2026, 3, 5, tzinfo=UTC), "r-mar-2"),
        _audit_row(datetime(2026, 3, 2, tzinfo=UTC), "r-mar-1"),
        _audit_row(datetime(2026, 1, 20, tzinfo=UTC), "r-jan"),
    ]
    scope = (" AND namespace IN {ns:Array(String)}", {"ns": ["team"]})
    scopes: list[str] = []
    reads: list[tuple[datetime, datetime, Any]] = []

    async def org_wide_scope(org: str) -> tuple[str, dict[str, Any]]:
        scopes.append(org)
        return scope

    async def list_page(org: str, **kw: Any) -> list[AuditRow]:
        assert (kw["scope_where"], kw["scope_params"]) == scope
        since, until, before = kw["since"], kw["until"], kw.get("before")
        reads.append((since, until, before))
        kept = [
            r
            for r in stored
            if since <= r.ts < until and (before is None or (r.ts, r.request_id) < before[:2])
        ]
        return kept[: kw["limit"]]

    async def nothing_named(org: str, events: Any, **_: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(sections, "AUDIT_PAGE", 1)
    monkeypatch.setattr(audit_app.audit_repo, "list_page", list_page)
    monkeypatch.setattr(audit_app, "readable_sources", nothing_named)
    monkeypatch.setattr(audit_app, "listed_namespaces", nothing_named)
    window = sections.Window(datetime(2026, 1, 15, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC))
    pages = [page async for page in sections.READERS["audit"].pages("acme", window)]
    assert [[r["request_id"] for r in p] for p in pages] == [
        ["r-mar-2"],
        ["r-mar-1"],
        [],
        ["r-jan"],
    ]
    assert all(set(r) == sections.ALLOWLIST["audit"] for p in pages for r in p)
    assert all(r["mirror"] is False for p in pages for r in p)
    assert scopes == ["acme"]
    mar, feb, jan = (
        (datetime(2026, 3, 1, tzinfo=UTC), window.until),
        (datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
        (window.since, datetime(2026, 2, 1, tzinfo=UTC)),
    )
    assert reads == [
        (*mar, None),
        (*mar, (stored[0].ts, "r-mar-2", None)),
        (*feb, None),
        (*jan, None),
    ]


async def test_the_audit_reader_reads_nothing_for_a_caller_who_reads_no_namespace(
    monkeypatch,
) -> None:
    async def org_wide_scope(org: str) -> None:
        return None

    async def list_page(org: str, **kw: Any) -> list[AuditRow]:
        raise AssertionError("no statement for a caller who reads none of the org")

    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(audit_app.audit_repo, "list_page", list_page)
    assert [p async for p in sections.READERS["audit"].pages("acme", WINDOW)] == [[]]


async def test_the_erasure_reader_keeps_the_window_and_allowlisted_fields(monkeypatch) -> None:
    requested = [
        ("e3", datetime(2026, 2, 3, tzinfo=UTC)),  # after the window
        ("e2", datetime(2026, 1, 15, tzinfo=UTC)),
        ("e1", datetime(2025, 12, 30, tzinfo=UTC)),  # before it: the walk stops
    ]
    pages_read: list[str | None] = []

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        pages_read.append(cursor)
        return requested, "next"

    async def status(erasure_id: str) -> dict[str, Any]:
        out = ErasureStatusOutput(found=True, erasure_id=erasure_id, residue={"t": 1})
        return {**out.model_dump(mode="json"), "added_later": "x"}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    pages = [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert [r["erasure_id"] for p in pages for r in p] == ["e2"]
    assert set(pages[0][0]) <= sections.ALLOWLIST["erasures"]
    assert pages_read == [None]


async def test_the_erasure_reader_reads_statuses_side_by_side_in_order(monkeypatch) -> None:
    """Up to STATUS_READS statuses are read at once, the page keeps the list's order, and
    one that fails fails the page."""
    requested = [(f"e{i}", datetime(2026, 1, 20 - i, tzinfo=UTC)) for i in range(10)]
    in_flight, most = 0, 0

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        return requested, None

    async def status(erasure_id: str) -> dict[str, Any] | None:
        nonlocal in_flight, most
        in_flight += 1
        most = max(most, in_flight)
        # Later ids answer first.
        await asyncio.sleep(0.001 * (10 - int(erasure_id[1:])))
        in_flight -= 1
        if erasure_id == "e9" and failing:
            raise RuntimeError("store down")
        return None if erasure_id == "e3" else {"erasure_id": erasure_id}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    failing = False
    pages = [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert [r["erasure_id"] for p in pages for r in p] == [f"e{i}" for i in range(10) if i != 3]
    assert most == sections.STATUS_READS
    failing = True
    with pytest.raises(ExceptionGroup) as failed:
        [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert failed.group_contains(RuntimeError, match="store down")


async def test_the_erasure_probe_reads_one_batch_and_the_rest_as_the_file_is_written(
    monkeypatch,
) -> None:
    """The first page holds the first STATUS_READS statuses alone, so the steps before the
    stream read a handful whatever the window holds; the rest of the list follows."""
    requested = [(f"e{i}", datetime(2026, 1, 20 - i, tzinfo=UTC)) for i in range(10)]
    asked: list[str] = []

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        return requested, None

    async def status(erasure_id: str) -> dict[str, Any]:
        asked.append(erasure_id)
        return {"erasure_id": erasure_id}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    pages = sections.READERS["erasures"].pages("acme", WINDOW)
    first = await anext(pages)
    assert [r["erasure_id"] for r in first] == [f"e{i}" for i in range(sections.STATUS_READS)]
    assert len(asked) == sections.STATUS_READS
    rest = [r["erasure_id"] for page in [p async for p in pages] for r in page]
    assert rest == [f"e{i}" for i in range(sections.STATUS_READS, 10)]


async def test_the_key_history_holds_public_keys_only(monkeypatch) -> None:
    keys = fake_audit_key(monkeypatch)
    keys.rotate()
    capture(monkeypatch)
    data = await pack_bytes(plan_of(["audit"]), {"audit": []})
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["key_history"] == [
        {"kid": keys.kids[i], "vkey": keys.vkey(i)} for i in range(2)
    ]
