"""`accepted_revision.refusal`: whether readers are served a memory row's head as
accepted, from the head `readable_version` found and the shared copy at its key; and
`shared_revision`, the version of a key's live shared copy."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pytest

from server.core.hashing import served_content_sha256
from server.memory.app import accepted_revision
from server.memory.app.handlers import ReadableRow
from server.memory.domain.promotion_source import promotion_source
from server.memory.store import shared as shared_repo

ORG, NS, KEY = "o", "ns", "pricing/plan"
REPORTED, CORRECTED = "The plan is $20 a month.", "The plan is $25 a month."


def _head(value: Any = CORRECTED, **kw: Any) -> ReadableRow:
    row: dict[str, Any] = {"agent": "cli", "user_id": "-", "session_id": "-"}
    row.update({"status": "active", "requires_review": False, **kw})
    return ReadableRow(
        version=7,
        content_sha256=served_content_sha256(value),
        full_content_sha256=served_content_sha256(value),
        **row,
    )


def _copy(value: Any, *, agent: str = "cli", key: str = KEY, **kw: Any) -> dict[str, Any]:
    """A shared row as `fetch_shared` returns it, promoted from `agent`'s row at `key`."""
    return {
        "value": json.dumps(value),
        "promoted_from": [promotion_source(ORG, NS, agent, "-", "-", key)],
        "tombstoned_at": None,
        "version": 3,
        **kw,
    }


class _Shared:
    """`loom.shared` by key, with every read it was asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, copies: dict[str, Any]) -> None:
        self.copies = copies
        self.reads: list[tuple[str, str, str, bool]] = []
        monkeypatch.setattr(shared_repo, "fetch_shared", self.fetch)

    async def fetch(
        self, org: str, namespace: str, memory_key: str, *, strong: bool = False
    ) -> Any:
        self.reads.append((org, namespace, memory_key, strong))
        found = self.copies.get(memory_key)
        if isinstance(found, Exception):
            raise found
        return found


def _refusal(head: ReadableRow) -> str:
    return asyncio.run(accepted_revision.refusal(ORG, NS, head, KEY))


def test_a_promoted_copy_is_compared_by_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored hash or a version in the comparison would refuse a copy that holds the
    head's text, or pass one that holds the reported text."""
    shared = _Shared(monkeypatch, {KEY: _copy(REPORTED)})
    assert _refusal(_head()) == "awaits_promotion"
    # The same text is agreement whatever the copy's version and the head's are.
    shared.copies[KEY] = _copy(CORRECTED, version=99)
    assert _refusal(_head()) == ""
    value = {"term": "plan", "price": 25}
    shared.copies[KEY] = {**_copy(value), "value": '{"price": 25,  "term": "plan"}'}
    assert _refusal(_head(value)) == ""
    shared.copies[KEY] = _copy("[REDACTED]")
    assert _refusal(_head()) == "awaits_promotion"


def test_projection_token_does_not_hide_an_unpromoted_change(monkeypatch) -> None:
    from server.memory.domain.trust import content_sha256_of
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")
    old = {"keep": 1}
    new = {"keep": 1, "note": None, "nested": {}}
    shared = _Shared(monkeypatch, {KEY: _copy(old)})
    head = _head(new)._replace(content_sha256=content_sha256_of(new))
    assert head.content_sha256 == content_sha256_of(old)
    assert _refusal(head) == "awaits_promotion"
    shared.copies[KEY] = _copy(new)
    assert _refusal(head) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", 0, False, {}, [], "", {"keep": 1, "note": None}])
async def test_readable_head_hashes_decoded_value_once(monkeypatch, value):
    from server.memory.app import handlers
    from server.memory.store import MemoryRow

    row = MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org=ORG,
        namespace=NS,
        agent="cli",
        user_id="-",
        session_id="-",
        memory_key=KEY,
        memory_type="semantic",
        value=value,
        confidence=1,
        version=7,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
    )

    async def by_id(*args, **kwargs):
        return row

    monkeypatch.setattr(handlers, "live_row_by_id", by_id)
    _Shared(monkeypatch, {KEY: _copy(value)})
    head = await handlers.readable_by_id(ORG, NS, row.memory_id)
    assert head is not None
    assert await accepted_revision.refusal(ORG, NS, head, KEY) == ""


@pytest.mark.parametrize(
    "head",
    [
        _head(status="proposed", requires_review=True),
        _head(requires_review=True),
        _head(status="duplicate"),
        _head(status="rejected"),
        _head(status="superseded"),
    ],
)
def test_a_head_awaiting_review_reads_no_shared_copy(
    monkeypatch: pytest.MonkeyPatch, head: ReadableRow
) -> None:
    """The review check first: a head that awaits review is refused whether or not the
    shared copy can be read."""
    shared = _Shared(monkeypatch, {KEY: RuntimeError("loom.shared was read")})
    assert _refusal(head) == "not_accepted"
    assert shared.reads == []


def test_a_conflicted_head_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    _Shared(monkeypatch, {})
    assert _refusal(_head(status="conflicted")) == ""


def test_a_tombstoned_copy_is_no_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A demoted copy serves no reader, so it blocks no resolve."""
    _Shared(monkeypatch, {KEY: _copy(REPORTED, tombstoned_at=datetime(2026, 1, 5))})
    assert _refusal(_head()) == ""


def test_a_copy_promoted_from_another_row_is_not_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy at the key came from another agent's row: this head never fed it."""
    _Shared(monkeypatch, {KEY: _copy(REPORTED, agent="other")})
    assert _refusal(_head()) == ""


def test_a_copy_promoted_under_another_key_is_not_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the report's own key is read: nothing looks for the copy elsewhere."""
    shared = _Shared(monkeypatch, {"team/plan": _copy(REPORTED)})
    assert _refusal(_head()) == ""
    assert [read[:3] for read in shared.reads] == [(ORG, NS, KEY)]


def test_the_shared_copy_is_read_strongly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that may miss a promotion another replica just acknowledged would refuse a
    resolve that follows it."""
    shared = _Shared(monkeypatch, {})
    assert _refusal(_head()) == ""
    assert shared.reads == [(ORG, NS, KEY, True)]


def test_a_copy_that_does_not_decode_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable copy is neither no copy nor agreement: the resolve fails."""
    _Shared(monkeypatch, {KEY: {**_copy(REPORTED), "value": "{not json"}})
    with pytest.raises(json.JSONDecodeError):
        _refusal(_head())


def test_the_shared_revision_is_the_live_copy_s_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """A demoted copy, or a read that is not strong, would name a revision no reader is
    served; a failed read must fail the caller, never answer as no copy."""
    shared = _Shared(monkeypatch, {KEY: _copy(CORRECTED, version=11)})

    def revision(key: str = KEY) -> int | None:
        return asyncio.run(accepted_revision.shared_revision(ORG, NS, key))

    assert revision() == 11
    assert revision("pricing/none") is None
    shared.copies[KEY] = _copy(CORRECTED, tombstoned_at=datetime(2026, 1, 5))
    assert revision() is None
    assert shared.reads == [
        (ORG, NS, KEY, True),
        (ORG, NS, "pricing/none", True),
        (ORG, NS, KEY, True),
    ]
    shared.copies[KEY] = RuntimeError("loom.shared could not be read")
    with pytest.raises(RuntimeError, match="could not be read"):
        revision()
