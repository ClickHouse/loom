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
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import count_state, saga, saga_steps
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
from server.identity.app.directory import IdentityDirectory
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
ENDED = datetime(2000, 1, 1, 12, 0, 0)
STAMP = receipts.reached_stamp(ENDED)
CLEAR = CountState(labels=False, hidden=(), at=STAMP)
RUN = "00000000-0000-4000-8000-00000000000a"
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
        {"state": replace(CLEAR, labels=True)},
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
    did not complete counts every store in its residue; and a state that says the org may
    hold a labelled row, or was not recorded again by the run that completed the saga, or
    a caller who is no org admin or does not read a hidden name, lets no count through."""
    reader = kw.pop("reader", ADMIN)
    assert _cut(["memory.tombstone"], ["loom.memory"], reader=reader, **kw) is None


@pytest.fixture
def postgres_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The census as the Postgres authority counts it: every ClickHouse store, and those it
    counts under that authority alone (`Substrate.pg_only`)."""
    monkeypatch.setattr(census.pg, "enabled", lambda: True)


def _namespace_substrates() -> dict[str, census.Substrate]:
    return {s.table: s for s in census._substrates("namespace") if s.counted_in("namespace")}


# The stores reached that are no census key: the document bucket's objects and noncurrent
# versions, counted by the verify step, and the process caches, which count nothing.
_NOT_CENSUS = {census.OBJECT_RESIDUE, receipts.NONCURRENT_RESIDUE, receipts.PROCESS_CACHES}


@pytest.mark.usefixtures("postgres_too")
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


@pytest.mark.usefixtures("postgres_too")
def test_every_step_the_table_names_is_a_namespace_step_whose_stores_it_names_alike() -> None:
    """Fails when the step table names a step a namespace saga does not run, or a step
    whose census keys the store table leaves out or gives another reach: a store reached
    answers its step's rows. The keys are the Postgres tables and every ClickHouse store,
    those counted under the Postgres authority alone included."""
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
        json.dumps({count_readers.COUNT_STATE: {"labels": False, "hidden": []}}),
    ):
        assert state_of(broken) is None, broken
    assert count_readers.state_in(json.dumps(CLEAR.as_detail())) == CLEAR
    for raw in ("", "not json", "[]", json.dumps({**CLEAR.as_detail(), "at": 0})):
        assert count_readers.state_in(raw) is None, raw


def test_a_state_recorded_again_keeps_every_yes_and_every_hidden_name() -> None:
    first = CountState(labels=True, hidden=("b",))
    again = CountState(labels=False, hidden=("a",))
    assert first.joined(again, STAMP) == CountState(True, ("a", "b"), STAMP)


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


# The label state as the store answers it, before a test stands in for it.
_STORED_LABELS = namespace_labels.may_hold_labelled_rows_now


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An org whose stored label state answers `labels`, with one restricted namespace,
    one restricted code namespace, one repository and one namespace under a default
    label."""
    held = {"labels": False}

    async def may_hold(org: str) -> bool:
        return held["labels"]

    async def labelled(org: str) -> frozenset[str]:
        return frozenset({"labelled"})

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows_now", may_hold)
    monkeypatch.setattr(namespace_labels, "labelled_names", labelled)
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory())  # type: ignore[arg-type]
    yield held
    directory_mod.use_directory(kept)


async def test_the_request_records_the_label_state_and_hidden_names(world: Any) -> None:
    """The state is read from the label state and the directory before any step: each
    erased name a restricted, a collection, a repository or a default label keeps from an
    org admin's own reach is named, and the plan already in `detail` stays."""
    names = ["plain", "secret", "code-secret", "col-team", "repo", "labelled"]
    detail = await count_state.with_recorded(
        json.dumps({"label_reach": "org"}), ORG, "namespace_list", json.dumps(names)
    )
    recorded = json.loads(detail)
    assert recorded["label_reach"] == "org"
    assert state_of(detail) == CountState(
        labels=False, hidden=("code-secret", "col-team", "labelled", "repo", "secret")
    )
    world["labels"] = True
    assert state_of(await count_state.with_recorded("", ORG, "namespace", "plain")) == CountState(
        labels=True, hidden=()
    )
    assert await count_state.with_recorded("", ORG, "user_id", "u-7") == ""


async def test_a_state_that_cannot_be_read_is_not_recorded(world: Any) -> None:
    """A state the directory cannot answer is left out, which tells no count; the erasure
    still runs."""
    directory_mod.use_directory(_Directory(broken=True))  # type: ignore[arg-type]
    assert await count_state.with_recorded("", ORG, "namespace", "plain") == ""


async def test_the_completing_run_records_the_state_again_and_stamps_it(world: Any) -> None:
    """The completing run joins what appeared while the steps ran (a labelled row) to the
    request's state and stamps it with its completion; a row whose request recorded none
    (an older build's) gets none, and one whose state cannot be read again keeps it
    unstamped."""
    first = await count_state.with_recorded("", ORG, "namespace", "plain")
    world["labels"] = True
    again = await count_state.recorded_again(first, ORG, "namespace", "plain", completed_at=ENDED)
    assert state_of(again) == CountState(labels=True, hidden=(), at=STAMP)
    assert await count_state.recorded_again("", ORG, "namespace", "plain", completed_at=ENDED) == ""
    directory_mod.use_directory(_Directory(broken=True))  # type: ignore[arg-type]
    kept = await count_state.recorded_again(first, ORG, "namespace", "plain", completed_at=ENDED)
    assert kept == first and state_of(kept) is not None and not state_of(kept).at  # type: ignore[union-attr]


@pytest.mark.label_state
async def test_a_process_with_no_label_loader_records_the_labelled_rows_the_store_holds(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the state takes the label state as this process keeps it. In a process
    with no label scope loader (the workers child that runs namespace_gc and the recovery
    worker, the CLI) `label_scope.may_hold_labelled_rows` answers no, so the request and
    the completing run would record and stamp "no labelled row" for an org that holds one.
    The org's removal entries and label sets are read from the store at each recording,
    never kept, and a read that fails records no state."""
    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows_now", _STORED_LABELS)
    monkeypatch.setattr(label_scope, "_labels_possible", None)
    assert await label_scope.may_hold_labelled_rows(ORG) is False
    ch = (
        RecordingCH()
        .on("FROM loom.label_removals", [])
        .on("FROM loom.label_sets", [{"held": 1}])
        .install(monkeypatch)
    )
    first = await count_state.with_recorded("", ORG, "namespace", "plain")
    assert state_of(first) == CountState(labels=True, hidden=())
    again = await count_state.recorded_again(first, ORG, "namespace", "plain", completed_at=ENDED)
    assert state_of(again) == CountState(labels=True, hidden=(), at=STAMP)
    assert len(ch.statements("FROM loom.label_removals")) == 2
    assert len(ch.statements("FROM loom.label_sets")) == 2

    def unread(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("label removals unread")

    RecordingCH().on("FROM loom.label_removals", unread).install(monkeypatch)
    assert await count_state.with_recorded("", ORG, "namespace", "plain") == ""


class _Registry(IdentityDirectory):
    """The wired directory with no restricted namespace, reading the repository registry
    through its own statements."""

    async def restricted_set(self, org: str) -> frozenset[str]:
        return frozenset()

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return set()

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False


def _registry(monkeypatch: pytest.MonkeyPatch, repositories: set[str]) -> RecordingCH:
    """`loom.code_repos` holding `repositories` of the org, answering an org read and a
    name's key read alike, behind the wired directory."""

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "LIMIT 1" in sql:  # one name's key read
            return [{"active": True, "row_kind": "page"}] if params["ns"] in repositories else []
        return [{"namespace": ns} for ns in sorted(repositories)]

    directory_mod.use_directory(_Registry())
    return RecordingCH().on("FROM loom.code_repos", rows).install(monkeypatch)


@pytest.mark.registry_rows
async def test_the_hidden_names_read_the_repository_registry_in_one_statement(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when recording the state asks the repository registry about each erased name
    with a statement of its own: a namespace_gc batch names hundreds, read before the steps
    and again at completion."""
    ch = _registry(monkeypatch, {"repo"})
    names = json.dumps(["plain", "repo", "other"])
    detail = await count_state.with_recorded("", ORG, "namespace_list", names)
    assert state_of(detail) == CountState(labels=False, hidden=("repo",))
    assert len(ch.statements("FROM loom.code_repos")) == 1


@pytest.mark.registry_rows
async def test_the_reader_check_reads_the_repository_registry_in_one_statement(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when checking that an org admin reads each hidden repository asks the
    registry about each name again, past the read that classified them: the org-wide read
    of a repository asks whether it is one."""
    from server.auth import context as auth_context

    async def shows(gate: Any, ns: str) -> bool:
        return await directory_mod.directory().is_repository(
            gate.org, ns, self_service_off_too=True
        )

    monkeypatch.setattr(auth_context, "org_wide_read_shows", shows)
    ch = _registry(monkeypatch, {"repo", "repo-2"})
    state = replace(CLEAR, hidden=("repo", "repo-2"))
    assert (await count_state.reader(ORG, ORG_ADMIN, state)).reads_hidden is True
    assert len(ch.statements("FROM loom.code_repos")) == 1


async def test_the_completed_row_holds_the_state_stamped_with_its_completion(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `saga._record_completed` writes the completed row without recording the
    state again: the request's unstamped state would tell no count, and a labelled row
    written while the steps ran would not be kept."""
    written: dict[str, Any] = {}

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_waits(*_: Any, **__: Any) -> list[Any]:
        return []

    async def checkpoint(**kw: Any) -> None:
        written.update(detail=kw["row"]["detail"], completed_at=kw["completed_at"])

    async def emit(**_: Any) -> str:
        return ""

    monkeypatch.setattr(saga.pg, "enabled", lambda: False)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
    monkeypatch.setattr(saga.governance_journal, "record", nothing)
    monkeypatch.setattr(saga.erasure_ledger, "waiting", no_waits)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    monkeypatch.setattr(saga.audit, "emit", emit)
    monkeypatch.setattr(saga.audit, "emit_strict", nothing)
    first = await count_state.with_recorded("", ORG, "namespace", "plain")
    world["labels"] = True  # a labelled row written while the steps ran
    run = saga._Run(
        input=ErasureRequestInput(
            org=ORG, scope_type="namespace", scope_value="plain", requester="ci"
        ),
        row={  # type: ignore[typeddict-item]
            "id": RUN,
            "org": ORG,
            "scope_type": "namespace",
            "scope_value": "plain",
            "requester": "ci",
            "actor": "human:ci",
            "attempts": 1,
            "requested_at": ENDED,
            "detail": first,
        },
        erasure_id=RUN,
        run_id=RUN,
        requested_at=ENDED,
        completed=set(),
        scope_value="plain",
    )
    await saga._record_completed(run)
    stamp = receipts.reached_stamp(written["completed_at"])
    assert state_of(written["detail"]) == CountState(labels=True, hidden=(), at=stamp)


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
