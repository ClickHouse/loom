"""The label of a copy (`labels.label_for_copy`, `copy_ops`): a copy never carries its
source's label columns as stored, and computes its own from what the source row passes
on, so a removal the source carries stays in the copy's label or in its removals. A copy
is labelled as its writer's write: a caller's (`memory.copy_to`, `memory.cross_promote`),
or a copy rule's owner's. A person's leaves the source namespace itself out where the
target does not label people's writes, as its `memory.set` would, and every other copy
names it. It is stored as a labelled write is: a copy whose label holds a person's entry
is that person's row, and a version of its key that is locked or pinned, under either
name, refuses it before anything is written.

The world: `t`'s default label is `k`; a row of `t` is copied into `u`; `n` is granted to
everyone in the org."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import namespace_labels, personal_namespace
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import ch, label_scope, request_work
from server.core.errors import LabelTooWideError, ValidationError
from server.core.label_scope import TargetGrants
from server.core.naming import shadow_of
from server.core.principals import PERSONAL_PREFIX
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
from server.memory.app import copy_ops, copy_rules, labels, run_reads
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.labels import LabelSet, Pair, Principal
from server.memory.store import conflict_candidates
from server.memory.store.conflict_candidates import PinnedHolder, WrittenLabel
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit import test_copy_embeds_in_the_call as embeds
from tests.unit.test_copy_embeds_in_the_call import writes  # noqa: F401 — fixture reuse
from tests.unit.test_rmt_write_is_typed import _every_column_row

ORG = "acme"


def _row(**columns: Any) -> Any:
    base = {"namespace": "t", "input_namespaces": [], "reach_removed": [], "memory_key": "a"}
    return SimpleNamespace(**{"memory_type": "semantic", "tags": [], **base, **columns})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`u`'s default label and whether it labels people's writes, which a test sets."""
    u: dict[str, Any] = {"default_label": frozenset(), "label_person_writes": False}

    async def label_state(org: str, names: Any, **_: Any) -> dict[str, NamespaceLabelFacts]:
        [source] = names
        return {source: NamespaceLabelFacts(default_label=("k",)), "k": NamespaceLabelFacts()}

    async def person_writes(org: str, namespace: str) -> bool:
        assert namespace == "u"
        return bool(u["label_person_writes"])

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        assert target == "u"
        return TargetGrants(
            target,
            default_label=u["default_label"],
            granted_everyone=frozenset({"n"}) & set(names),
        )

    async def ready() -> bool:
        return True

    monkeypatch.setattr(run_reads, "label_state", label_state)
    monkeypatch.setattr(namespace_labels, "label_person_writes", person_writes)
    monkeypatch.setattr(namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    return u


_LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")


def _built(label: dict[str, Any] | None = None) -> dict[str, Any]:
    """The row a copy of a labelled source builds into `u`."""
    src = _every_column_row().model_copy(
        update={
            "input_namespaces": ["r#0"],
            "label_set_id": 77,
            "reach_removed": ["n#0:everyone"],
            "derived_from_run": "run-1",
        }
    )
    return copy_ops.copied_memory_row(
        src,
        org=src.org,
        namespace="u",
        agent="-",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='"v"',
        from_memory_id=src.memory_id,
        from_namespace=src.namespace,
        actor="human:carol",
        label=label,
    )


def test_a_copy_resets_the_label_columns() -> None:
    """Fails when a copy carries the source's label columns as stored: a shadow's set id
    in another namespace names no set there."""
    row = _built()
    assert {c: row[c] for c in _LABEL_COLUMNS} == label_scope.head_defaults()
    label = LabelSet(("k#0",), ("n#0:everyone",), "bot", "workload")
    row = _built(labels.label_columns(label))
    assert {c: row[c] for c in _LABEL_COLUMNS} == labels.label_columns(label)


def test_evidence_of_passes_on_the_holder_of_every_removal() -> None:
    row = _row(input_namespaces=["r#0"], reach_removed=["n#2:everyone", "k#0:default_label"])
    assert labels.evidence_of(row) == ("k#0", "n#2", "r#0")


async def test_a_default_label_entry_stays_in_the_copys_label(world: Any) -> None:
    """Fails when a copy of a row of `t` into `u` drops `k`, which `t`'s default label
    names and `u`'s does not: `u`'s readers outside `k` would be served it."""
    label = await labels.label_for_copy(ORG, _row(), "u", "carol")
    assert (label.entries, label.reach_removed) == (("k#0",), ())


async def test_a_default_label_entry_the_destination_names_is_a_removal(world: Any) -> None:
    world["default_label"] = frozenset({"k"})
    label = await labels.label_for_copy(ORG, _row(), "u", "carol")
    assert (label.entries, label.reach_removed) == ((), ("k#0:default_label",))


async def test_a_removal_the_source_carries_stays_a_removal(world: Any) -> None:
    row = _row(reach_removed=["n#0:everyone"])
    label = await labels.label_for_copy(ORG, row, "u", "carol")
    assert (label.entries, label.reach_removed) == (("k#0",), ("n#0:everyone",))


_PERSON = Principal("carol", "", "", "person", "person", "", "tok", "")
_BOT = Principal("sa:filer", "", "", "bot", "registered_bot", "sa:filer", "tok", "")


def _caller(p: Principal) -> labels.WriteContext:
    """`p`'s write into `u` by `memory.copy_to`."""
    return labels.WriteContext(ORG, "u", OPERATIONS_BY_NAME["memory.copy_to"], None, p, "")


async def test_a_persons_copy_leaves_the_source_namespace_out(world: Any) -> None:
    """Fails when a person's own copy of a row of `t` into `u` names `t`, which the
    person's own reach stands in for as it does for its `memory.set`, or drops what a
    reader of the row needs beside `t`: `k`, which `t`'s default label names, and the
    removal the row carries."""
    label = await labels.label_for_copy(ORG, _row(), "u", _caller(_PERSON))
    assert (label.entries, label.reach_removed, label.writer_rule) == (("k#0",), (), "person")
    world["default_label"] = frozenset({"k"})
    row = _row(reach_removed=["n#0:everyone"])
    label = await labels.label_for_copy(ORG, row, "u", _caller(_PERSON))
    assert (label.entries, label.reach_removed) == ((), ("k#0:default_label", "n#0:everyone"))


async def test_a_bot_copy_names_the_source_namespace(world: Any) -> None:
    """Fails when a bot's copy of a row of `t` into `u` leaves `t` out: `u`'s readers who
    cannot read `t` would be served what the same bot's `memory.set` after reading the
    row labels `t`; or when the call's ledger row does not name the bot rule, which a
    rollback check reads."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        label = await labels.label_for_copy(ORG, _row(), "u", _caller(_BOT))
    assert (bag.writer_rule, bag.writer_kind) == ("bot", "registered_bot")
    assert (label.entries, label.writer_rule, label.writer_kind) == (
        ("k#0", "t#0"),
        "bot",
        "registered_bot",
    )


async def test_a_persons_copy_into_a_target_that_labels_peoples_writes_names_the_source(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person's copy into a target that labels people's writes leaves the
    source namespace out, which the person's `memory.set` there would name; or names the
    person's own personal collection, which no write of the person's carries."""
    world["label_person_writes"] = True
    label = await labels.label_for_copy(ORG, _row(), "u", _caller(_PERSON))
    assert (label.entries, label.writer_rule) == (("k#0", "t#0"), "person")

    async def owner(client: Any, org: str, namespace: str) -> str:
        return "carol"

    mine = f"{PERSONAL_PREFIX}carol"
    monkeypatch.setattr(labels.own_namespace, "person_behind", lambda auth, org: "carol")
    monkeypatch.setattr(personal_namespace, "namespace_owner", owner)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    label = await labels.label_for_copy(ORG, _row(namespace=mine), "u", _caller(_PERSON))
    assert label.entries == ("k#0",)


async def test_a_copy_rules_copy_is_labelled_as_its_owners(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy rule runs on its owner's standing, so its copy is labelled as the owner's
    `memory.copy_to` would be. Fails when its copy of a row of `t` into `u`, which does not
    label people's writes, names `t`, hiding it from the readers of `u` the rule copies for
    and from the reviewers who decide it; when its copy into `u` once `u` labels people's
    writes leaves `t` out, or names the owner's own personal collection; or when the
    call's ledger row names another rule than the person's."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        label = await labels.label_for_copy(ORG, _row(), "u", "carol")
    assert (bag.writer_rule, bag.writer_kind) == ("person", "person")
    assert (label.entries, label.writer_rule, label.writer_kind) == (("k#0",), "person", "person")
    world["label_person_writes"] = True
    label = await labels.label_for_copy(ORG, _row(), "u", "carol")
    assert label.entries == ("k#0", "t#0")

    async def owner(client: Any, org: str, namespace: str) -> str:
        return "carol"

    monkeypatch.setattr(personal_namespace, "namespace_owner", owner)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    mine = _row(namespace=f"{PERSONAL_PREFIX}carol")
    assert (await labels.label_for_copy(ORG, mine, "u", "Carol")).entries == ("k#0",)
    label = await labels.label_for_copy(ORG, mine, "u", "dave")
    assert label.entries == tuple(sorted(("k#0", f"{mine.namespace}#0")))


async def test_a_rule_whose_owner_names_no_subject_copies_as_a_bot(world: Any) -> None:
    """A rule's owner names no subject when its actor is a pipeline's or of no known kind
    (`trust.subject_of`). Fails when its copy is labelled as a person's, which leaves the
    source namespace out where the target does not label people's writes and serves the
    row to every reader of the target."""
    label = await labels.label_for_copy(ORG, _row(), "u", "")
    assert (label.entries, label.writer_rule) == (("k#0", "t#0"), "bot")


async def test_a_callers_copy_with_no_writer_bound_is_labelled_as_a_bots(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy a caller asked for, on a server that requires sign-in, is stored
    unlabelled because no writer is bound to the request: it would serve what the source
    row names to every reader of the destination. It is labelled as a bot's copy is."""
    bare = labels.WriteContext(ORG, "u", OPERATIONS_BY_NAME["memory.copy_to"], None, None, "")
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *_: bare))
    label, user = await copy_ops._shared_label(ORG, _row(), "u", "memory.copy_to")
    assert label is not None and user == "-"
    assert (label.entries, label.writer_rule) == (("k#0", "t#0"), "bot")


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """A copy's label state as its pass records it, and the identity `_shared_row` reads
    the key's versions at, whose live version under the other name it supersedes."""
    other = SimpleNamespace(namespace="u", memory_key="k2", pinned=False, memory_id="m-u")
    seen: dict[str, list[Any]] = {"recorded": [], "read_at": [], "live": [other], "hidden": []}

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        seen["recorded"].append((target, label))

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        seen["read_at"].append((identity.namespace, identity.agent, identity.user_id, key))
        live, hidden = tuple(seen["live"]), tuple(seen["hidden"])
        return Pair(
            served=next((r for r in live if r not in hidden), None), hidden=hidden, live=live
        )

    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(copy_ops, "request_scope", lambda: None)
    return seen


def _fields(src: Any) -> dict[str, Any]:
    """The fields of a copy of `src` into `u` at the key `k2`."""
    return {
        "org": src.org,
        "namespace": "u",
        "agent": "-",
        "memory_key": "k2",
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "version": 7,
        "value": '"v"',
        "from_memory_id": src.memory_id,
        "from_namespace": src.namespace,
        "actor": "human:carol",
        "op": "memory.copy_to",
        "ch": None,
    }


async def _judged(src: Any, label: LabelSet | None, user: str, **fields: Any) -> Any:
    """The copy's row as `_shared_row` builds it, with its label state as its pass stores
    it (`_store_label_state`)."""
    shared = await copy_ops._shared_row(src, label, user, **fields)
    named = {k: fields[k] for k in ("org", "namespace", "actor", "ch")}
    await copy_ops._store_label_state(shared, label, **named)
    return shared


async def test_a_labelled_copy_a_caller_asks_for_is_stored_in_the_shadow(
    stored: dict[str, list[Any]],
) -> None:
    """Fails when a caller's copy that names a namespace is stored in the destination
    itself, before its label entries are written, or leaves the key's live version under
    the other name live beside it."""
    src = _every_column_row()
    label = LabelSet(("k#0",), (), "person", "person")
    row, superseded, _ = await _judged(src, label, "-", **_fields(src))
    assert (row["namespace"], row["input_namespaces"]) == (shadow_of("u"), ["k#0"])
    assert stored["recorded"] == [("u", label)] and superseded == stored["live"]
    assert (row["user_id"], stored["read_at"]) == ("-", [("u", "-", "-", "k2")])
    # An unlabelled copy is stored in the destination, and writes no label state.
    row, superseded, _ = await _judged(src, None, "-", **_fields(src))
    assert (row["namespace"], row["input_namespaces"]) == ("u", [])
    assert len(stored["recorded"]) == 1 and superseded == []


async def test_a_kept_copy_and_a_copy_beside_a_kept_version_supersede_nothing(
    stored: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy kept for its person leaves the key's shared version under the other name as
    it was, and a shared copy leaves a person's kept version there live
    (`Pair.others`)."""
    src = _every_column_row()
    kept = LabelSet(("k#0", label_scope.kept_entry("x@example.com")), (), "person", "person")
    row, superseded, _ = await copy_ops._shared_row(src, kept, "-", **_fields(src))
    assert row["namespace"] == shadow_of("u") and superseded == []

    beside = SimpleNamespace(namespace=shadow_of("u"), memory_key="k2", pinned=False)

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(beside,), live=(beside,), kept_side=(beside,))

    monkeypatch.setattr(labels, "key_pair", key_pair)
    row, superseded, _ = await copy_ops._shared_row(src, None, "-", **_fields(src))
    assert row["namespace"] == "u" and superseded == []


async def test_a_kept_copy_over_the_shared_version_at_its_row_key_is_refused(
    stored: dict[str, list[Any]],
) -> None:
    """A kept copy is filed under its person in the shadow, where a shared labelled version
    stored under that person's user holds the same row key: the copy would replace the
    version every other reader reads, so it is refused 422 `kept_beside_shared` before
    anything is written."""
    src = _every_column_row()
    stored["live"] = [_version(shadow_of("u"), input_namespaces=["k#0"])]
    kept = LabelSet(("k#0", label_scope.kept_entry("p")), (), "person", "person")
    with pytest.raises(ValidationError) as refused:
        await copy_ops._shared_row(src, kept, "p", **_fields(src))
    assert refused.value.extra == {"reason": "kept_beside_shared"}
    assert stored["recorded"] == []


async def test_a_held_version_a_copy_leaves_as_it_was_refuses_nothing(
    stored: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's pinned and locked kept version under the other name stays beside a copy,
    which neither replaces nor supersedes it, so it refuses the copy neither 409 nor
    423."""
    src = _every_column_row()
    beside = _version(shadow_of("u"), pinned=True, lock_mode="read_only")

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(beside,), live=(beside,), kept_side=(beside,))

    monkeypatch.setattr(labels, "key_pair", key_pair)
    row, superseded, _ = await copy_ops._shared_row(src, None, "-", **_fields(src))
    assert row["namespace"] == "u" and superseded == []


def test_a_copy_rules_copy_supersedes_no_kept_version_under_the_other_name() -> None:
    """`copy_one`'s head under the other name: the live one goes with the copy, but a
    person's kept version, and any beside a kept copy, stays."""
    kept_entry = label_scope.kept_entry("x@example.com")
    plain = SimpleNamespace(tombstoned_at=None, input_namespaces=[])
    kept_head = SimpleNamespace(tombstoned_at=None, input_namespaces=["k#0", kept_entry])
    kept = LabelSet(("k#0", kept_entry), (), "person", "person")
    assert copy_ops._superseded(None, plain) == [plain]
    assert copy_ops._superseded(LabelSet(("k#0",), (), "person", "person"), plain) == [plain]
    assert copy_ops._superseded(None, kept_head) == []
    assert copy_ops._superseded(kept, plain) == []
    assert copy_ops._superseded(None, SimpleNamespace(tombstoned_at="gone")) == []
    assert copy_ops._superseded(None, None) == []


async def test_a_bot_copy_of_a_persons_row_is_filed_under_the_person(
    world: Any, stored: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's copy of a row it read for one person carries the person's entry. Fails when
    that copy is filed under no user: a write that carries a person entry is that person's
    row (`labels.person_user`), and the person's erasure deletes the rows filed under
    them."""

    async def no_account(org: str, person: str) -> None:
        return None

    monkeypatch.setattr(labels.aliases, "account_handle", no_account)
    read = _row(input_namespaces=[f"user:p/{_BOT.family}"])
    label = await labels.label_for_copy(ORG, read, "u", _caller(_BOT))
    assert (label.entries, label.person) == (("k#0", "t#0", f"user:p/{_BOT.family}"), "p")
    user = await labels.person_user(_caller(_BOT), label, "-")
    src = _every_column_row()
    row, _, _ = await copy_ops._shared_row(src, label, user, **_fields(src))
    assert (row["namespace"], row["user_id"]) == (shadow_of("u"), "p")
    assert stored["read_at"] == [("u", "-", "p", "k2")]


def _version(namespace: str, **columns: Any) -> SimpleNamespace:
    """A live version of the copy's key at its identity, under `namespace`."""
    return SimpleNamespace(
        **{"namespace": namespace, "memory_key": "k2", "memory_id": f"m-{namespace}"}
        | {"pinned": False, "lock_mode": "", "lock_until": None, **columns}
    )


_LABELLED = LabelSet(("k#0",), (), "person", "person")


@pytest.mark.parametrize(
    ("label", "held", "status"),
    [
        # A labelled copy, stored in the shadow, over the target's pinned version.
        (_LABELLED, _version("u", pinned=True), 409),
        (_LABELLED, _version("u", lock_mode="read_only"), 423),
        # An unlabelled copy, stored in the target, over the shadow's.
        (None, _version(shadow_of("u"), pinned=True), 409),
        (None, _version(shadow_of("u"), lock_mode="read_only"), 423),
    ],
    ids=["pinned_target", "locked_target", "pinned_shadow", "locked_shadow"],
)
@pytest.mark.parametrize("served", [True, False], ids=["served", "hidden"])
async def test_a_copy_over_a_held_version_under_either_name_is_refused(
    stored: dict[str, list[Any]], label: LabelSet | None, held: Any, status: int, served: bool
) -> None:
    """Fails when a copy is stored over a version of its key at its identity that is
    pinned or locked, under the name it is stored in or the other one, which the write
    would supersede unpinned or unlocked; when its label state is written first; or when
    the refusal names a version the caller is not served."""
    src = _every_column_row()
    stored["live"], stored["hidden"] = [held], [] if served else [held]
    with pytest.raises(HTTPException) as refused:
        await copy_ops._shared_row(src, label, "-", **_fields(src))
    assert refused.value.status_code == status and stored["recorded"] == []
    assert (held.memory_id in str(refused.value.detail)) is served


@pytest.mark.pinned_holders
async def test_a_labelled_copy_beside_a_pinned_row_of_the_target_is_refused(
    stored: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy stored in the shadow is judged against the shadow's pinned rows
    alone: a pinned row of another identity in the target holds the key, as it does for
    the caller's `memory.set` of the same text; or when the pins of the copy's own label
    set in the shadow are not asked for beside the target's."""
    looked_in: list[tuple[str, int]] = []

    async def holders(
        ch: Any, writer: Any, keys: Any, scope_ids: Any, *, written: WrittenLabel, **_: Any
    ) -> Any:
        looked_in.append((writer.namespace, written.label_set_id))
        if writer.namespace != "u":
            return {}
        [key], [scope_id] = keys, scope_ids
        holder = PinnedHolder(
            scope_id=scope_id,
            memory_id="m-pin",
            user_id="-",
            session_id="-",
            content_sha256="0" * 64,
            own=False,
        )
        return {(key, scope_id): holder}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    stored["live"] = []
    # A text whose validity ended stands beside another identity's pin (`pin_guard.refuses`).
    src = _every_column_row().model_copy(update={"valid_to": None})
    with pytest.raises(HTTPException) as refused:
        await copy_ops._shared_row(src, _LABELLED, "-", **_fields(src))
    assert refused.value.status_code == 409
    assert looked_in == [("u", _LABELLED.label_set_id)]
    assert stored["recorded"] == []


@pytest.mark.usefixtures("writes")
@pytest.mark.parametrize("copy", embeds.COPIES, ids=["copy_to", "cross_promote"])
async def test_a_labelled_copy_over_a_pinned_row_at_its_identity_tombstones_nothing(
    copy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller's copy whose label stores it in `b`'s shadow lands over `b`'s
    pinned unlabelled version at the same identity: the copy would be stored and the
    pinned version tombstoned as superseded, where an unlabelled copy is refused."""
    pinned = embeds._row("b", pinned=True)
    written: list[Any] = []
    recorded: list[Any] = []
    superseded: list[Any] = []

    async def write_copy(row: Any, value: Any, **_: Any) -> bool:
        written.append(row)
        return True

    async def labelled(*_: Any) -> tuple[LabelSet, str]:
        return _LABELLED, "-"

    async def versions(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(pinned, (), (pinned,))

    async def record_write(*args: Any, **_: Any) -> None:
        recorded.append(args)

    async def supersede(rows: Any, op: str) -> None:
        superseded.extend(rows)

    monkeypatch.setattr(copy_ops, "_shared_label", labelled)
    monkeypatch.setattr(labels, "key_pair", versions)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    monkeypatch.setattr(copy_ops, "_write_copy", write_copy)
    with pytest.raises(HTTPException) as refused:
        await copy()
    assert refused.value.status_code == 409
    assert (written, recorded, superseded) == ([], [], [])


async def test_a_label_too_wide_copy_is_refused_by_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy whose label cannot be stored is reported by the error's code
    rather than the label rule that refused it, or fails the run."""

    async def too_wide(row: Any, **_: Any) -> Outcome:
        raise LabelTooWideError("too wide", namespaces=["r1", "r2"], limit=1, cause="width")

    monkeypatch.setattr(copy_rules, "copy_one", too_wide)
    out = await copy_rules._propose(_row(), Outcome("would_apply", "", "id-1"), waits=False)
    assert out == (Outcome("refused", "label_too_wide", "id-1"), None, False)


# `copy_ops._shared_label` as the server runs it, which the `writes` fixture replaces.
_SHARED_LABEL = copy_ops._shared_label
# A decision's or another kind's row, whose typed record its kind's ops write beside it.
_KIND_ROWS = [
    {"memory_type": "decision"},
    {"memory_type": "requirement"},
    {"memory_type": "semantic", "tags": ["decision"]},
]
_KIND_IDS = ["decision", "requirement", "tagged_decision"]


@pytest.mark.parametrize("kind", _KIND_ROWS, ids=_KIND_IDS)
@pytest.mark.parametrize("writer", ["carol", ""], ids=["person", "no_subject"])
async def test_the_label_of_a_kind_rows_copy_stored_apart_is_refused(
    world: Any, kind: dict[str, Any], writer: str
) -> None:
    """A copy keeps its source's type and tags. Fails when the label of a copy of a
    decision's or another kind's row that names a namespace is answered, a copy with no
    principal behind it, labelled as a derivation leg's row, included: the copy would be
    stored in the destination's shadow, beside no typed record, where a redaction of the
    destination's versions never reaches it. Fails too when the refusal is another than a
    restore's, 422 `label_too_wide` with cause `record`."""
    with pytest.raises(LabelTooWideError) as refused:
        await labels.label_for_copy(ORG, _row(**kind), "u", writer)
    assert (refused.value.extra["cause"], refused.value.extra["limit"]) == ("record", 0)
    assert str(refused.value).startswith(labels.KIND_ROW_STORED)
    # Where the destination's readers read what the label names, it is a removal, and
    # the copy is stored in the destination beside its records.
    world["default_label"] = frozenset({"k", "t"})
    label = await labels.label_for_copy(ORG, _row(**kind), "u", writer)
    assert not label.stored_apart and label.reach_removed


@pytest.fixture
def labelled(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`memory.copy_to` and `memory.cross_promote` over the `writes` fixture, from `A`,
    whose default label names `a_default`, into `b`, whose default label names
    `b_default`, labelled by `labels.label_for_copy` as the caller's copy; the label state
    each writes, and the blacklist checks and the reads of the key's versions in `b`."""
    seen = request.getfixturevalue("writes")
    state = SimpleNamespace(
        writes=seen, a_default=("k",), b_default=frozenset(), recorded=[], checked=[], read=[]
    )

    async def label_state(org: str, names: Any, **_: Any) -> dict[str, NamespaceLabelFacts]:
        assert (org, list(names)) == ("o", ["A"])
        return {"A": NamespaceLabelFacts(default_label=state.a_default), "k": NamespaceLabelFacts()}

    async def person_writes(org: str, namespace: str) -> bool:
        return False

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        assert target == "b"
        return TargetGrants(target, default_label=state.b_default)

    async def ready() -> bool:
        return True

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        state.recorded.append((target, label))

    async def enforce(**named: Any) -> None:
        state.checked.append(named["namespace"])

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        state.read.append((identity.namespace, key))
        return Pair(None, (), ())

    monkeypatch.setattr(run_reads, "label_state", label_state)
    monkeypatch.setattr(namespace_labels, "label_person_writes", person_writes)
    monkeypatch.setattr(namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(copy_ops, "_shared_label", _SHARED_LABEL)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", enforce)
    return state


@pytest.mark.parametrize("kind", _KIND_ROWS, ids=_KIND_IDS)
@pytest.mark.parametrize("copy", embeds.COPIES, ids=["copy_to", "cross_promote"])
async def test_a_copy_of_a_kind_row_stored_apart_is_refused(
    labelled: Any, copy: Any, kind: dict[str, Any]
) -> None:
    """Fails when `memory.copy_to` or `memory.cross_promote` writes a decision's or another
    kind's row whose label stores it in the destination's shadow; when the refusal is
    another than a restore's, 422 `label_too_wide` with cause `record`, naming the label's
    namespaces; or when the destination's blacklist or versions of the key are read, or
    anything is written, audited or entered in the label state, first."""
    labelled.writes.source = embeds._row("A", **kind)
    with pytest.raises(LabelTooWideError) as refused:
        await copy()
    assert refused.value.extra == {
        "reason": "label_too_wide",
        "namespaces": ["k"],
        "limit": 0,
        "cause": "record",
    }
    assert str(refused.value).startswith(labels.KIND_ROW_STORED)
    assert (labelled.checked, labelled.read, labelled.recorded) == ([], [], [])
    assert (labelled.writes.rows(), labelled.writes.audited) == ([], [])


@pytest.mark.parametrize("copy", embeds.COPIES, ids=["copy_to", "cross_promote"])
async def test_a_copy_of_another_row_stored_apart_is_written_in_the_shadow(
    labelled: Any, copy: Any
) -> None:
    """Fails when a copy of a row of no kind is refused for a label that stores it apart."""
    await copy()
    [row] = labelled.writes.rows()
    assert (row["namespace"], row["memory_type"], row["input_namespaces"]) == (
        shadow_of("b"),
        "semantic",
        ["k#0"],
    )
    [(target, label)] = labelled.recorded
    assert (target, label.entries, labelled.checked, labelled.read) == (
        "b",
        ("k#0",),
        ["b"],
        [("b", "deploy/freeze")],
    )


@pytest.mark.parametrize(
    ("a_default", "b_default", "removed"),
    [((), frozenset(), []), (("k",), frozenset({"k"}), ["k#0:default_label"])],
    ids=["unlabelled", "removals"],
)
@pytest.mark.parametrize("copy", embeds.COPIES, ids=["copy_to", "cross_promote"])
async def test_a_copy_of_a_kind_row_stored_in_the_destination_is_written(
    labelled: Any, copy: Any, a_default: tuple[str, ...], b_default: Any, removed: list[str]
) -> None:
    """Fails when a copy of a decision's row whose label names no namespace, removals
    alone included, is refused: it is stored in the destination itself, beside the
    destination's records."""
    labelled.a_default, labelled.b_default = a_default, b_default
    labelled.writes.source = embeds._row("A", memory_type="decision")
    await copy()
    [row] = labelled.writes.rows()
    assert (row["namespace"], row["memory_type"], row["input_namespaces"]) == (
        "b",
        "decision",
        [],
    )
    assert row["reach_removed"] == removed


@pytest.mark.parametrize("kind", _KIND_ROWS, ids=_KIND_IDS)
@pytest.mark.parametrize("served", [True, False], ids=["served", "hidden"])
@pytest.mark.parametrize("copy", embeds.COPIES, ids=["copy_to", "cross_promote"])
async def test_a_copy_stored_apart_over_a_kind_row_at_its_key_is_refused(
    labelled: Any,
    monkeypatch: pytest.MonkeyPatch,
    copy: Any,
    served: bool,
    kind: dict[str, Any],
) -> None:
    """A copy of a fact whose label names `k` is stored in `b`'s shadow and supersedes
    the key's versions in `b` itself. Where one of them is a decision's or another kind's
    row the caller reads, the copy is refused 422 `label_too_wide`, cause `record`, naming
    the label's namespaces, before anything is written, audited, entered in the label
    state or superseded; sent under another `target_key`, one that holds no such row, as
    its text says, it is written in the shadow. Fails when the copy lands in the shadow
    over the kind row and the kind row is tombstoned, its record left paired with a
    version no reader is served. A kind row the caller does not read is not judged, so
    the refusal says nothing of it: the copy is written and that row superseded as
    private work (`labels.supersede_unserved`), as any hidden version under the other
    name is."""
    there = embeds._row("b", memory_id="m-b", **kind)
    superseded: list[Any] = []
    unserved: list[Any] = []

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        labelled.read.append((identity.namespace, key))
        if key != there.memory_key:
            return Pair(None, (), ())
        hidden = () if served else (there,)
        return Pair(there if served else None, hidden, (there,))

    async def supersede(rows: Any, op: str) -> None:
        superseded.extend(rows)

    async def supersede_unserved(rows: Any, op: str) -> None:
        unserved.extend(rows)

    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    monkeypatch.setattr(labels, "supersede_unserved", supersede_unserved)
    if not served:
        await copy()
        [row] = labelled.writes.rows()
        assert (row["namespace"], row["memory_type"]) == (shadow_of("b"), "semantic")
        assert (superseded, unserved) == ([], [there])
        return
    with pytest.raises(LabelTooWideError) as refused:
        await copy()
    assert refused.value.extra == {
        "reason": "label_too_wide",
        "namespaces": ["k"],
        "limit": 0,
        "cause": "record",
    }
    assert str(refused.value) == labels.KIND_COPY_OVER_TEXT.format(names="k")
    assert (labelled.recorded, superseded, unserved) == ([], [], [])
    assert (labelled.writes.rows(), labelled.writes.audited) == ([], [])
    # The way out the text gives: another target_key, one that holds no such row.
    await _copied_to(copy, "deploy/elsewhere")
    [row] = labelled.writes.rows()
    assert (row["namespace"], row["memory_key"]) == (shadow_of("b"), "deploy/elsewhere")
    assert (superseded, unserved) == ([], [])


async def _copied_to(copy: Any, target_key: str) -> None:
    """`copy`, one of `embeds.COPIES`, sent with `target_key`."""
    if copy is embeds.COPIES[0]:
        await copy_ops.handle_memory_copy_to(
            MemoryCopyToInput(
                from_org="o",
                from_namespace="A",
                memory_key="deploy/freeze",
                to_namespace="b",
                target_key=target_key,
            )
        )
        return
    await copy_ops.handle_memory_cross_promote(
        MemoryCrossPromoteInput(
            from_org="o",
            from_namespace="A",
            from_memory_id=embeds._MID,
            to_namespace="b",
            target_key=target_key,
        )
    )
