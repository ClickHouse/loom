"""`memory.copy_to` and `memory.cross_promote` copy a source a read serves with its text.
A row past its expiry is not found, as `memory.get` answers its key, whatever its
`on_expire`. A redacted row, the shell an `anonymize` expiry leaves included, holds a
marker in place of its text and is refused with 422 before the copy's label is computed.
A row whose expiry is ahead is copied, with that expiry when it anonymizes the row. Each
refusal fails when a row is written."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError, ValidationError
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryCopyToInput
from server.memory.app import copy_ops
from server.memory.domain import protection
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_VALUE
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import MemoryRow
from tests.unit.test_cross_promote_source_scope import _MID, _promote, _row, _source
from tests.unit.test_cross_promote_source_scope import wired as wired

_OTHER_ID = "22222222-2222-2222-2222-222222222222"
_EXPIRY = ("expires_at", "on_expire", "expire_reason")


def _copy() -> MemoryCopyToInput:
    return MemoryCopyToInput(from_org="o", from_namespace="A", memory_key="k", to_namespace="b")


def _keyed(monkeypatch: pytest.MonkeyPatch, row: MemoryRow) -> list[dict[str, Any]]:
    """`row` as the source `memory.copy_to` reads by key, found past its expiry unless the
    read is sent `include_expired=False`, as the store's read answers; the keywords of
    each read."""
    reads: list[dict[str, Any]] = []

    async def _by_key(identity: Any, key: str, **kw: Any) -> MemoryRow | None:
        reads.append(kw)
        hidden = kw.get("include_expired", True) is False and protection.expired(row)
        return None if hidden or key != row.memory_key else row

    monkeypatch.setattr(memory_repo, "get_by_key", _by_key)
    return reads


def _expiring(hours: int, on_expire: str) -> MemoryRow:
    """The source with an expiry `hours` from now, in the past when negative."""
    expires_at = naive_utc_now() + timedelta(hours=hours)
    stored = {"expires_at": expires_at, "on_expire": on_expire, "expire_reason": "task done"}
    return _row("A").model_copy(update=stored)


@pytest.mark.parametrize("on_expire", ["", "tombstone", "demote", "anonymize"])
async def test_copy_to_finds_no_source_past_its_expiry(
    monkeypatch: pytest.MonkeyPatch, wired: list[Any], on_expire: str
) -> None:
    """Fails when the key read keeps a row past its expiry, which the sweep has not
    reached yet, and its text is copied into a namespace where it has no end."""
    reads = _keyed(monkeypatch, _expiring(-1, on_expire))
    with pytest.raises(NotFoundError, match="source memory 'k' not found in o/A"):
        await copy_ops.handle_memory_copy_to(_copy())
    assert [read["include_expired"] for read in reads] == [False]
    assert wired == []


@pytest.mark.parametrize("on_expire", ["", "tombstone", "demote", "anonymize"])
async def test_cross_promote_finds_no_source_past_its_expiry(
    monkeypatch: pytest.MonkeyPatch, wired: list[Any], on_expire: str
) -> None:
    """The id read has no expiry filter, so the handler answers a row past its expiry as
    an id that does not exist. Fails when the row is copied, or when the two answers
    differ."""
    _source(monkeypatch, _expiring(-1, on_expire))
    with pytest.raises(NotFoundError) as past_its_expiry:
        await copy_ops.handle_memory_cross_promote(_promote())
    with pytest.raises(NotFoundError) as missing:
        await copy_ops.handle_memory_cross_promote(_promote(from_memory_id=_OTHER_ID))
    assert str(past_its_expiry.value).replace(_MID, "<id>") == str(missing.value).replace(
        _OTHER_ID, "<id>"
    )
    assert wired == []


@pytest.mark.parametrize(
    ("on_expire", "carried"),
    [("anonymize", True), ("tombstone", False), ("demote", False)],
)
async def test_a_source_whose_expiry_is_ahead_is_copied_by_both_ops(
    monkeypatch: pytest.MonkeyPatch, wired: list[Any], on_expire: str, carried: bool
) -> None:
    """Fails when a hand copy of a row whose expiry anonymizes it is stored with no
    expiry, or when one that deletes or demotes the row is carried."""
    src = _expiring(24, on_expire)
    _keyed(monkeypatch, src)
    _source(monkeypatch, src)
    await copy_ops.handle_memory_copy_to(_copy())
    await copy_ops.handle_memory_cross_promote(_promote())
    expiry = [src.expires_at, "anonymize", "task done"] if carried else [None, "", ""]
    assert [[row[c] for c in _EXPIRY] for row in wired] == [expiry, expiry]
    assert [row["redacted_at"] for row in wired] == [None, None]


@pytest.mark.parametrize(
    "shell",
    [
        {"value": REDACTED_VALUE, "redaction_reason": "a person's request"},
        {"value": ANONYMIZED_VALUE, "redaction_reason": ANONYMIZED_REASON},
    ],
    ids=["redaction", "anonymize_expiry"],
)
async def test_a_redacted_source_is_refused_by_both_ops_before_its_label_is_computed(
    monkeypatch: pytest.MonkeyPatch, wired: list[Any], shell: dict[str, Any]
) -> None:
    """Fails when a copy of a redacted row is written: it would be an unredacted row
    whose value is the marker."""
    src = _row("A").model_copy(update={"redacted_at": naive_utc_now(), **shell})
    _keyed(monkeypatch, src)
    _source(monkeypatch, src)

    async def _label(*_: Any) -> tuple[None, str]:
        raise AssertionError("the label of a refused copy was computed")

    monkeypatch.setattr(copy_ops, "_shared_label", _label)
    for op in (
        lambda: copy_ops.handle_memory_copy_to(_copy()),
        lambda: copy_ops.handle_memory_cross_promote(_promote()),
    ):
        with pytest.raises(ValidationError) as refused:
            await op()
        assert (refused.value.status_code, refused.value.to_detail()) == (
            422,
            {
                "code": "VALIDATION_FAILED",
                "message": "a redacted memory holds no text to copy",
                "reason": "redacted",
            },
        )
    assert wired == []
