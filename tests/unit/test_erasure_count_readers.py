"""The table of which namespace erasure steps and stores an org admin is told the counts of
(`count_readers`), the state a namespace erasure records for it (`count_state`), and the
caller's scope it is decided on. A step or store the table does not name is withheld, and
every one it names is held to the census registry and the saga's step list. CH-free."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.auth import directory as directory_mod
from server.auth import namespace_labels, reach
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import label_scope
from server.erasure.app import count_state, saga_steps
from server.erasure.domain import count_readers, receipts
from server.erasure.domain.count_readers import (
    NAMESPACE_STEPS,
    NAMESPACE_STORES,
    CountState,
    Reach,
    Reader,
    cut_for,
    state_of,
)
from server.erasure.store import census
from server.erasure.store.steps_pg import pg_census
from server.operations.base import Role

ORG = "acme"
ENDED = datetime(2000, 1, 1, 12, 0, 0)
STAMP = receipts.reached_stamp(ENDED)
CLEAR = CountState(labels=False, mirrors=False, hidden=(), at=STAMP)
ADMIN = Reader(org_admin=True, platform_admin=False, reads_hidden=True)
ORG_ADMIN = AuthInfo(
    subject="owner@example.com",
    org=ORG,
    namespaces=("*",),
    roles=(Role.ORG_ADMIN,),
    is_service_account=False,
)


def _cut(
    steps: list[str], stores: list[str], *, reader: Reader = ADMIN, **kw: Any
) -> count_readers.Cut | None:
    args: dict[str, Any] = {"scope_type": "namespace", "status": "completed", "state": CLEAR}
    args |= kw
    return cut_for(
        args["scope_type"],
        args["status"],
        args["state"],
        reader,
        completed_stamp=STAMP,
        steps=steps,
        stores=stores,
    )


def test_a_step_or_store_the_tables_do_not_name_is_withheld() -> None:
    """Fails closed: a step or a store this build's table does not name (one a newer build
    added, one of another plane) is cut, as are the org-wide idempotency step and store,
    whose rows no principal is served whole."""
    cut = _cut(
        ["memory.tombstone", "idempotency.delete", "new_plane.delete"],
        ["loom.memory", "loom.idempotency", "loom.new_plane_rows", "copy:loom.memory"],
    )
    assert cut is not None
    assert cut.steps == {"idempotency.delete", "new_plane.delete"}
    assert cut.stores == {"loom.idempotency", "loom.new_plane_rows", "copy:loom.memory"}


def test_the_instance_transfers_are_told_to_a_platform_admin_alone() -> None:
    told = _cut(["instance_transfers.drop"], ["loom.instance_transfer_orgs"])
    assert told is not None and told.steps and told.stores
    platform = _cut(
        ["instance_transfers.drop"],
        ["loom.instance_transfer_orgs"],
        reader=replace(ADMIN, platform_admin=True),
    )
    assert platform is not None and platform.whole


@pytest.mark.parametrize(
    "kw",
    [
        {"scope_type": "user_id"},
        {"scope_type": "session"},
        {"scope_type": "speaker"},
        {"status": "failed"},
        {"status": "in_progress"},
        {"state": None},
        {"state": replace(CLEAR, labels=True)},
        {"state": replace(CLEAR, mirrors=True)},
        {"state": replace(CLEAR, at="")},
        {"state": replace(CLEAR, at=receipts.reached_stamp(datetime(2000, 1, 2)))},
        {"reader": replace(ADMIN, org_admin=False)},
        {"reader": replace(ADMIN, reads_hidden=False)},
    ],
    ids=lambda kw: "-".join(f"{k}={v!r}"[:40] for k, v in kw.items()),
)
def test_a_receipt_tells_no_count_unless_its_scope_state_status_and_reader_all_let_it(
    kw: dict[str, Any],
) -> None:
    """A user erasure takes the user's rows in every namespace, their own personal
    collection included; a session's and a speaker's have rules of their own; a receipt that
    did not complete counts every store in its residue; and a state that is missing, says
    the org may hold a labelled row or a name had a mirror, or was not recorded again by
    the run that completed the saga, or a caller who is no org admin or does not read a
    hidden name, lets no count through."""
    reader = kw.pop("reader", ADMIN)
    assert _cut(["memory.tombstone"], ["loom.memory"], reader=reader, **kw) is None


def _namespace_substrates() -> dict[str, census.Substrate]:
    return {s.table: s for s in census._substrates("namespace") if s.counted_in("namespace")}


# The stores reached that are no census key: the document bucket's objects and noncurrent
# versions, counted by the verify step, and the process caches, which count nothing.
_NOT_CENSUS = {census.OBJECT_RESIDUE, receipts.NONCURRENT_RESIDUE, receipts.PROCESS_CACHES}


def test_every_store_the_table_names_is_counted_by_the_namespace_column_alone() -> None:
    """Fails when the table tells a census key whose namespace count reaches past the
    erased namespaces' own rows (`ns_pred`, `ns_also`: another namespace's answers, a
    window, a mirror, the whole org) as the scope's, or one whose owning step is not in the
    step table with the same reach."""
    substrates = _namespace_substrates()
    owners = {k: step for step, keys in census.step_owners("namespace").items() for k in keys}
    for store, kind in NAMESPACE_STORES.items():
        if store in _NOT_CENSUS:
            continue
        sub = substrates[store]
        if kind is Reach.SCOPE:
            assert (sub.ns_pred, sub.ns_also) == (None, None), store
        assert NAMESPACE_STEPS[owners[store]] is kind, store
    assert NAMESPACE_STEPS[census._OBJECT_OWNER] is NAMESPACE_STORES[census.OBJECT_RESIDUE]


def test_every_step_the_table_names_is_a_namespace_step_whose_stores_it_names_alike() -> None:
    """Fails when the step table names a step a namespace saga does not run, or a step
    whose census keys (Postgres's too) the store table leaves out or gives another reach:
    a store reached answers its step's rows."""
    ran = {name for name, _ in saga_steps.steps_for("namespace")}
    owned: dict[str, list[str]] = {}
    for step, keys in census.step_owners("namespace").items():
        owned.setdefault(step, []).extend(keys)
    for key, step in pg_census("namespace").items():
        owned.setdefault(step, []).append(key)
    for step, kind in NAMESPACE_STEPS.items():
        assert step in ran, step
        assert owned.get(step), step
        assert {NAMESPACE_STORES.get(k) for k in owned[step]} == {kind}, step


def test_a_state_reads_only_in_its_own_shape() -> None:
    whole = {count_readers.COUNT_STATE: CLEAR.as_detail()}
    assert state_of(json.dumps(whole)) == CLEAR
    assert state_of(whole) == CLEAR
    for broken in (
        "",
        "not json",
        "[]",
        json.dumps({count_readers.COUNT_STATE: []}),
        json.dumps({count_readers.COUNT_STATE: {**CLEAR.as_detail(), "labels": 0}}),
        json.dumps({count_readers.COUNT_STATE: {**CLEAR.as_detail(), "hidden": [1]}}),
        json.dumps({count_readers.COUNT_STATE: {"labels": False, "mirrors": False}}),
    ):
        assert state_of(broken) is None, broken


def test_a_state_recorded_again_keeps_every_yes_and_every_hidden_name() -> None:
    first = CountState(labels=False, mirrors=True, hidden=("b",))
    again = CountState(labels=True, mirrors=False, hidden=("a",))
    assert first.joined(again, STAMP) == CountState(True, True, ("a", "b"), STAMP)


class _Directory:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken

    async def restricted_set(self, org: str) -> frozenset[str]:
        if self.broken:
            raise ClassificationUnavailable("no snapshot")
        return frozenset({"secret"})

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return {"code-secret"}

    async def is_repository(self, org: str, namespace: str, **_: Any) -> bool:
        return namespace == "repo"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An org whose label state answers `labels`, whose names have a mirror when
    `mirrors`, with one restricted namespace, one restricted code namespace, one
    repository and one namespace under a default label."""
    held = {"labels": False, "mirrors": False}

    async def may_hold(org: str) -> bool:
        return held["labels"]

    async def mirrors_of(org: str, names: Any, **_: Any) -> dict[str, str]:
        return {"acl-1": names[0]} if held["mirrors"] else {}

    async def labelled(org: str) -> frozenset[str]:
        return frozenset({"labelled"})

    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", may_hold)
    monkeypatch.setattr(saga_steps, "mirrors_of", mirrors_of)
    monkeypatch.setattr(namespace_labels, "labelled_names", labelled)
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory())  # type: ignore[arg-type]
    yield held
    directory_mod.use_directory(kept)


async def test_the_request_records_the_label_state_mirrors_and_hidden_names(world: Any) -> None:
    """The state is read from the label state, the mirror registry and the directory before
    any step: each erased name a restricted, a collection, a repository or a default label
    keeps from an org admin's own reach is named, and the plan already in `detail` stays."""
    names = ["plain", "secret", "code-secret", "col-team", "repo", "labelled"]
    detail = await count_state.with_recorded(
        json.dumps({"label_reach": "org"}), ORG, "namespace_list", json.dumps(names)
    )
    recorded = json.loads(detail)
    assert recorded["label_reach"] == "org"
    assert state_of(detail) == CountState(
        labels=False,
        mirrors=False,
        hidden=("code-secret", "col-team", "labelled", "repo", "secret"),
    )
    world.update(labels=True, mirrors=True)
    assert state_of(await count_state.with_recorded("", ORG, "namespace", "plain")) == CountState(
        labels=True, mirrors=True, hidden=()
    )
    assert await count_state.with_recorded("", ORG, "user_id", "u-7") == ""


async def test_a_state_that_cannot_be_read_is_not_recorded(world: Any) -> None:
    """A state the directory cannot answer is left out, which tells no count; the erasure
    still runs."""
    directory_mod.use_directory(_Directory(broken=True))  # type: ignore[arg-type]
    assert await count_state.with_recorded("", ORG, "namespace", "plain") == ""


async def test_the_completing_run_records_the_state_again_and_stamps_it(world: Any) -> None:
    """The completing run joins what appeared while the steps ran (a labelled row, a mirror
    the run reached) to the request's state and stamps it with its completion; a row whose
    request recorded none (an older build's) gets none, and one whose state cannot be read
    again keeps it unstamped."""
    first = await count_state.with_recorded("", ORG, "namespace", "plain")
    world["labels"] = True
    again = await count_state.recorded_again(
        first, ORG, "namespace", "plain", mirrors=2, completed_at=ENDED
    )
    assert state_of(again) == CountState(labels=True, mirrors=True, hidden=(), at=STAMP)
    assert (
        await count_state.recorded_again(
            "", ORG, "namespace", "plain", mirrors=0, completed_at=ENDED
        )
        == ""
    )
    directory_mod.use_directory(_Directory(broken=True))  # type: ignore[arg-type]
    kept = await count_state.recorded_again(
        first, ORG, "namespace", "plain", mirrors=0, completed_at=ENDED
    )
    assert kept == first and state_of(kept) is not None and not state_of(kept).at  # type: ignore[union-attr]


async def test_the_reader_is_an_org_admin_on_its_own_token_with_no_narrowed_audience(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await count_state.reader(ORG, ORG_ADMIN, CLEAR) == Reader(True, False, True)
    platform = replace(ORG_ADMIN, roles=(Role.ORG_ADMIN, Role.PLATFORM_ADMIN))
    assert (await count_state.reader(ORG, platform, CLEAR)).platform_admin is True
    other = replace(ORG_ADMIN, org="other")
    assert await count_state.reader(ORG, other, CLEAR) == Reader(False, False, False)
    scoped = replace(ORG_ADMIN, ns_roles=(("team", "admin"),))
    assert (await count_state.reader(ORG, scoped, CLEAR)).org_admin is False
    monkeypatch.setattr(reach, "narrowed", lambda: True)
    assert (await count_state.reader(ORG, ORG_ADMIN, CLEAR)).org_admin is False


async def test_a_hidden_collection_is_read_only_by_an_admin_the_collection_admits(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import context as auth_context

    readable: list[str] = []

    async def collections(org: str) -> list[str]:
        return readable

    monkeypatch.setattr(auth_context, "readable_collections", collections)
    state = replace(CLEAR, hidden=("col-team",))
    assert (await count_state.reader(ORG, ORG_ADMIN, state)).reads_hidden is False
    readable.append("col-team")
    assert (await count_state.reader(ORG, ORG_ADMIN, state)).reads_hidden is True
