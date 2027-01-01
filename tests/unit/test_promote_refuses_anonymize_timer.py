"""memory.promote refuses a row that carries an expiry whose action is `anonymize`:
loom.shared has no expiry column, so a copy could not carry it. A row whose expiry
tombstones or demotes it, and a row with no expiry, is promoted. The refusal answers
before the shared layer is read or anything is embedded, and after the refusals that read
nothing of the shared layer.

The source is read as `memory.get` reads a key, so a row past its expiry, whatever its
action, answers as a missing key. A redacted row, including the shell an `anonymize`
expiry leaves, holds no text to promote and is refused, after the refusal of each class
the shared layer cannot carry."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import (
    DefinitionPromotionRefusedError,
    LabelledCopyRefusedError,
    LoomServerError,
    ValidationError,
)
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import expiry, promote
from server.memory.domain.expire_reasons import ANONYMIZED_VALUE
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import MemoryRow, shared
from server.memory.store.rows import _hydrate, build_memory_version_row

_DUE = datetime(2099, 1, 1, tzinfo=UTC)
_GONE = datetime(2000, 1, 1, tzinfo=UTC)
_ANONYMIZES: dict[str, Any] = {"expires_at": _DUE, "on_expire": "anonymize"}
# A row a redaction stamped, and what its promotion answers.
_REDACTED: dict[str, Any] = {"value": REDACTED_VALUE, "redacted_at": datetime(2026, 9, 13)}
_REDACTED_REFUSAL = {
    "code": "VALIDATION_FAILED",
    "message": "a redacted memory holds no text to promote",
    "reason": "redacted",
}


def _row(**columns: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "a note",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**{**base, **columns})


def _past_expiry(row: MemoryRow) -> bool:
    return row.expires_at is not None and to_naive_utc(row.expires_at) <= naive_utc_now()


async def _promoted(
    monkeypatch: pytest.MonkeyPatch, row: MemoryRow, reads: list[dict[str, Any]] | None = None
) -> None:
    """Promote `row` with every step past the refusals made to fail the case: the
    embedder, the promotion's admission and each insert into the shared layer. `reads`
    takes what each read of the source was sent."""

    async def _get(*_a: Any, **sent: Any) -> MemoryRow | None:
        if reads is not None:
            reads.append(sent)
        # As the store's keyed read: a row past its expiry is hidden from a read that
        # asks for none.
        return None if not sent.get("include_expired", True) and _past_expiry(row) else row

    def _step(name: str) -> Any:
        def reach(*_a: Any, **_k: Any) -> Any:
            raise AssertionError(f"the promotion reached {name}")

        return reach

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(promote, "get_embedder", _step("the embedder"))
    monkeypatch.setattr(promote, "_promotion_admission", _step("the admission"))
    monkeypatch.setattr(shared, "insert_shared_row", _step("a shared row"))
    monkeypatch.setattr(shared, "insert_shared_embedding", _step("a shared embedding"))
    await promote.handle_memory_promote(
        MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key=row.memory_key)
    )


@pytest.mark.asyncio
async def test_a_row_whose_expiry_anonymizes_it_is_refused_before_the_shared_layer_is_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that carries an expiry ahead whose action is `anonymize`: the call answers
    422 `ANONYMIZE_EXPIRY_PROMOTION_REFUSED` with a message that names no step to take,
    before the embedder, the promotion's admission or an insert is reached. Fails when
    such a row is copied to the shared layer, or when the refusal answers after a read of
    it."""
    with pytest.raises(HTTPException) as e:
        await _promoted(monkeypatch, _row(**_ANONYMIZES))
    assert e.value.status_code == 422
    assert e.value.detail["code"] == "ANONYMIZE_EXPIRY_PROMOTION_REFUSED"
    assert e.value.detail["message"] == (
        "memory.promote refuses a row whose expiry anonymizes it: shared memory carries no expiry."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("on_expire", ["", "tombstone", "demote", "anonymize"])
async def test_a_row_past_its_expiry_answers_as_a_missing_key(
    monkeypatch: pytest.MonkeyPatch, on_expire: str
) -> None:
    """A row past its expiry that no sweep has reached, whatever its action: the source
    is read once, with no row past its expiry, and the call answers 404
    `RESOURCE_NOT_FOUND` as it does for a key no row holds, before the embedder, the
    promotion's admission or an insert is reached. Fails when the read takes a row past
    its expiry, which is then copied to the shared layer or answers the refusal of an
    expiry that is still ahead."""
    reads: list[dict[str, Any]] = []
    with pytest.raises(HTTPException) as e:
        await _promoted(monkeypatch, _row(expires_at=_GONE, on_expire=on_expire), reads)
    assert e.value.status_code == 404
    assert e.value.detail == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "source memory not found: 'k'",
    }
    assert [sent.get("include_expired") for sent in reads] == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("on_expire", ["", "tombstone", "demote"])
async def test_a_row_whose_expiry_is_ahead_passes_every_refusal(
    monkeypatch: pytest.MonkeyPatch, on_expire: str
) -> None:
    """A row whose expiry is ahead and tombstones or demotes it is read and passes every
    refusal: the promotion goes on to the embedder. Fails when the handler refuses a row
    whose `tombstone` or `demote` expiry is ahead."""
    with pytest.raises(AssertionError, match="the promotion reached the embedder"):
        await _promoted(monkeypatch, _row(expires_at=_DUE, on_expire=on_expire))


def _swept(row: MemoryRow) -> MemoryRow:
    """`row` as the store serves it once the expiry sweep applied its action."""
    columns = expiry.plan(row, now=naive_utc_now(), cfg=expiry.ExpiryConfig())
    return _hydrate(build_memory_version_row(row, version=row.version + 1, **columns))


@pytest.mark.asyncio
async def test_the_shell_an_anonymize_expiry_leaves_is_refused_as_a_redacted_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shell the sweep leaves of a row whose expiry anonymized it carries no expiry
    and no action, and its value is the expiry's marker: the call answers 422
    `VALIDATION_FAILED` with the reason `redacted` before the embedder, the promotion's
    admission or an insert is reached. Fails when the marker is copied to the shared layer
    as the row's text."""
    shell = _swept(_row(expires_at=_GONE, on_expire="anonymize"))
    assert (shell.expires_at, shell.on_expire, shell.value) == (None, "", ANONYMIZED_VALUE)
    assert shell.redacted_at is not None
    with pytest.raises(ValidationError) as e:
        await _promoted(monkeypatch, shell)
    assert e.value.to_detail() == _REDACTED_REFUSAL


def test_a_redacted_row_is_refused_with_a_reason_of_its_own() -> None:
    """A row a redaction stamped holds its marker in place of its text: it answers 422
    `VALIDATION_FAILED` with the reason `redacted`, which tells it from every other
    validation failure. Fails when a redacted row passes the refusals, or answers with no
    reason."""
    with pytest.raises(ValidationError) as e:
        promote._refuse_unshareable(_row(**_REDACTED))
    assert e.value.status_code == 422
    assert e.value.to_detail() == _REDACTED_REFUSAL


@pytest.mark.parametrize(
    ("columns", "code"),
    [
        ({"label_set_id": 7}, "LABELLED_COPY_REFUSED"),
        ({"requires_review": True}, "AUTH_INSUFFICIENT"),
        ({"memory_type": "profile"}, "BLOCK_PROMOTION_REFUSED"),
        ({"sensitivity": "high"}, "HIGH_SENSITIVITY_PROMOTION_REFUSED"),
    ],
    ids=["labelled", "unreviewed", "block", "high"],
)
def test_a_redacted_row_of_a_refused_class_answers_the_refusal_of_its_class(
    columns: dict[str, Any], code: str
) -> None:
    """A redacted row that is labelled, an unreviewed proposal, a block row or a `high`
    one answers the refusal of that class, which stands whatever the row holds. Fails
    when such a row answers for its redaction."""
    with pytest.raises((HTTPException, LoomServerError)) as e:
        promote._refuse_unshareable(_row(**_REDACTED, **columns))
    detail = e.value.detail if isinstance(e.value, HTTPException) else e.value.to_detail()
    assert detail["code"] == code


def test_the_row_a_demote_expiry_leaves_is_not_refused() -> None:
    """The row the sweep leaves of a `demote` expiry keeps its text with its expiry
    cleared: it is no redacted row and passes the refusals."""
    demoted = _swept(_row(expires_at=_GONE, on_expire="demote"))
    assert (demoted.expires_at, demoted.redacted_at, demoted.value) == (None, None, "a note")
    promote._refuse_unshareable(demoted)
    promote._refuse_anonymize_expiry(demoted)


@pytest.mark.asyncio
async def test_a_high_row_with_such_an_expiry_answers_as_any_high_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `high` row is refused for its sensitivity whatever its expiry: the refusal of
    its class answers first. Fails when a `high` row that carries an `anonymize` expiry
    answers the expiry's code."""
    with pytest.raises(HTTPException) as e:
        await _promoted(monkeypatch, _row(sensitivity="high", **_ANONYMIZES))
    assert e.value.detail["code"] == "HIGH_SENSITIVITY_PROMOTION_REFUSED"


@pytest.mark.asyncio
async def test_a_labelled_row_with_such_an_expiry_answers_as_any_labelled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled row is refused as a copy out of its label whatever its expiry. Fails
    when a labelled row that carries an `anonymize` expiry answers the expiry's code."""
    with pytest.raises(LabelledCopyRefusedError):
        await _promoted(monkeypatch, _row(label_set_id=7, **_ANONYMIZES))


@pytest.mark.asyncio
async def test_a_definition_with_such_an_expiry_answers_its_own_refusal_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definition is promoted only from its namespace-wide row. One stored under an
    agent's own identity that also carries an `anonymize` expiry answers the definition's
    refusal, which stands whatever is done about the expiry. Fails when the expiry's
    refusal answers first, for a row that stays refused once the expiry is gone."""
    row = _row(memory_type="definition", memory_key="definition/churn", **_ANONYMIZES)
    with pytest.raises(DefinitionPromotionRefusedError):
        await _promoted(monkeypatch, row)


@pytest.mark.parametrize(
    "timer",
    [
        {},
        {"expires_at": _DUE},
        {"expires_at": _DUE, "on_expire": "tombstone"},
        {"expires_at": _DUE, "on_expire": "demote"},
        # A stored action with no expiry removes nothing.
        {"on_expire": "anonymize"},
    ],
    ids=["no-expiry", "default-action", "tombstone", "demote", "action-without-an-expiry"],
)
def test_a_row_whose_expiry_does_not_anonymize_it_is_not_refused(timer: dict[str, Any]) -> None:
    """The refusal is for an expiry that anonymizes: a row with no expiry, with one whose
    action tombstones or demotes, or with a stored action and no expiry passes it and the
    shared layer's other refusals."""
    row = _row(**timer)
    promote._refuse_unshareable(row)
    promote._refuse_anonymize_expiry(row)
