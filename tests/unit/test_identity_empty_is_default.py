"""An empty `user_id` or `session_id` on an op that takes the whole identity tuple is an
absent one: the wire model holds the default, so a write stores the row where a call that
leaves the field out reads it."""

from __future__ import annotations

import pytest

from server.core.naming import SENTINEL
from server.memory.api.models_common import IdentityId, _Identity
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput
from server.operations.registry import OPERATIONS_BY_NAME

_WHO = {"org": "o", "namespace": "n", "agent": "a"}
_MAPPING = IdentityId.__metadata__[0]


@pytest.mark.parametrize("field", ["user_id", "session_id"])
def test_an_empty_identity_field_of_a_write_is_the_default(field: str) -> None:
    """Fails when `memory.set` keeps the empty string: the row is then stored under an
    identity no default read addresses."""
    wrote = MemorySetInput(**_WHO, memory_key="k", value="v", **{field: ""})
    read = MemoryGetInput(**_WHO, memory_key="k")

    assert getattr(wrote, field) == SENTINEL == getattr(read, field)


def test_a_named_or_blank_identity_field_is_kept_as_sent() -> None:
    """Fails when the mapping trims or rewrites a value other than the empty string."""
    got = _Identity(**_WHO, user_id="u1", session_id=" ")

    assert (got.user_id, got.session_id) == ("u1", " ")


def test_the_run_id_is_not_mapped() -> None:
    """Fails when the mapping reaches `run_id`, whose empty value the run ops read."""
    assert _Identity(**_WHO, run_id="").run_id == ""


def test_every_op_on_the_identity_tuple_maps_an_empty_user_and_session() -> None:
    """Fails when an op's input model redeclares `user_id` or `session_id` with the
    default and without the shared type, which would store or read the empty string."""
    missed = [
        f"{name}.{field}"
        for name, op in sorted(OPERATIONS_BY_NAME.items())
        if issubclass(op.input_model, _Identity)
        for field in ("user_id", "session_id")
        if op.input_model.model_fields[field].default == SENTINEL
        and _MAPPING not in op.input_model.model_fields[field].metadata
    ]

    assert missed == []
    # The scan reads the ops it is about: a write and a read by key among them.
    assert issubclass(OPERATIONS_BY_NAME["memory.set"].input_model, _Identity)
    assert issubclass(OPERATIONS_BY_NAME["memory.history"].input_model, _Identity)
