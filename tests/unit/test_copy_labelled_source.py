"""No copy is made out of a namespace with a default label: `memory.copy_to` and
`memory.cross_promote` refuse such a source with 422 `source_labelled` and write nothing,
for a caller the gate admits to the source because it holds the label. A copy is a plain
row of its destination and carries no label, so it would serve the source's rows to the
destination's readers who do not hold it. A copy that stays in the labelled namespace stays
behind its label and is written, and a labelled destination is copied into as any other,
since its label applies to the copy at read. With auth off every caller reads every
namespace: nothing is refused and no label state is read.

The writes are the stubs of `test_copy_embeds_in_the_call.py`; the gate and the label
state are the real ones over a label state the test gives.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.errors import ValidationError
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
from server.memory.app import copy_ops
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_copy_embeds_in_the_call import _MID, COPIES, _Writes
from tests.unit.test_copy_embeds_in_the_call import writes as writes

IDS = ["copy_to", "cross_promote"]


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Sign-in on, a caller who reads the source `A`, the destination `b` and the label
    namespace `k`, and the org's label state: each namespace's default label (`default`),
    and each read of it (`reads`)."""
    state = SimpleNamespace(default={}, reads=0)

    async def load(org: str) -> namespace_labels._OrgState:
        state.reads += 1
        rows = [{"namespace": n, "default_label": k} for n, k in state.default.items()]
        return namespace_labels._state_of(rows)

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(
        AuthInfo(
            subject="alice",
            org="o",
            namespaces=("A", "b", "k"),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    yield state
    set_current_auth(None)
    grant_cache.clear()


@pytest.mark.parametrize("copy", COPIES, ids=IDS)
async def test_a_copy_out_of_a_labelled_namespace_is_refused_and_writes_nothing(
    writes: _Writes, labels: Any, copy: Any
) -> None:
    labels.default = {"A": ["k"]}
    with pytest.raises(ValidationError) as refused:
        await copy()
    assert refused.value.extra["reason"] == "source_labelled"
    assert "'o/A' has a default label" in refused.value.message
    assert (writes.rows(), writes.queued, writes.audited) == ([], [], [])


async def _copy_to_itself() -> None:
    await copy_ops.handle_memory_copy_to(
        MemoryCopyToInput(
            from_org="o",
            from_namespace="A",
            memory_key="deploy/freeze",
            to_namespace="A",
            target_key="deploy/freeze-copy",
        )
    )


async def _cross_promote_to_itself() -> None:
    await copy_ops.handle_memory_cross_promote(
        MemoryCrossPromoteInput(
            from_org="o", from_namespace="A", from_memory_id=_MID, to_namespace="A"
        )
    )


@pytest.mark.parametrize("copy", [_copy_to_itself, _cross_promote_to_itself], ids=IDS)
async def test_a_copy_that_stays_in_a_labelled_namespace_is_written(
    writes: _Writes, labels: Any, copy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy stays behind the namespace's label, which the gate applies at read."""

    async def registered(org: str, namespace: str, **_: Any) -> None:
        return None  # `A` holds the source row

    monkeypatch.setattr(copy_ops, "refuse_new_name", registered)
    labels.default = {"A": ["k"]}
    await copy()
    (row,) = writes.rows()
    assert row["namespace"] == "A"


@pytest.mark.parametrize("copy", COPIES, ids=IDS)
async def test_a_copy_into_a_labelled_namespace_is_written(
    writes: _Writes, labels: Any, copy: Any
) -> None:
    labels.default = {"b": ["k"]}
    await copy()
    (row,) = writes.rows()
    assert row["namespace"] == "b"


async def test_with_auth_off_nothing_is_refused_and_no_label_state_is_read(
    labels: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels.default = {"A": ["k"]}
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    await namespace_labels.refuse_labelled_source("o", "A", "b")
    assert labels.reads == 0
