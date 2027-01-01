"""Each entry of a bulk memory write labelled on its own (`bulk_labels.write_labelled`): an
entry its label refuses answers that reason as its verdict and is not written, a plain
entry goes to the batch path, and one whose label, over its own or the version it
replaces, names a namespace, or whose key holds a version in the shadow or one hidden
from the writer, is written alone as memory.set writes it, its label stored first, with
every other entry of its key, up to the call's bound; every result keeps its entry's
place, carries its label, and is listed where the batch lists its verdict."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import audit_label, idempotency, pg
from server.core.errors import (
    PER_ITEM_OVER_KEPT_LIMIT_TEXT,
    BackendUnavailableError,
    ChecksRequiredError,
    DerivationRequiredError,
    LoomServerError,
    PerItemLabelOverLimitError,
    QuotaExceededError,
    RequestDeadlineError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.pg_lease import PublicationPending, answered
from server.memory.api.models_bulk import (
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_common import ChecksHeld
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput, OntologyNote
from server.memory.app import bulk_labels, bulk_set, labels, write
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.write_notes import Noted
from server.memory.domain.labels import (
    Claims,
    Evidence,
    ItemEntry,
    ItemEvidence,
    LabelSet,
    Pair,
    Resolved,
    Settled,
    TargetFacts,
    principal_of,
)
from server.memory.domain.set_chunk_session import SetChunks
from server.memory.domain.suite_gate import Held
from server.memory.store import pg_memory
from server.observability import audit, metrics
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.item_link_rows import insert_sql
from tests.unit.test_experiment_liveness import bulk_write_stubs

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")
BULK_SET = bulk_set.handle_memory_bulk_set  # as written, for a case that runs it
BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


class Calls:
    def __init__(self) -> None:
        self.batched: list[list[str]] = []
        self.batch_options: list[dict[str, Any]] = []
        self.alone: list[Any] = []
        # memory key -> the error its write alone raises, or the answer's fields.
        self.raises: dict[str, Exception] = {}
        self.answers: dict[str, dict[str, Any]] = {}
        # memory key -> the 409 detail of a pinned key or peer: the write raises it, and its
        # dry run answers `rejected` with it, as memory.set does.
        self.pinned: dict[str, dict[str, Any]] = {}
        # memory key -> its live versions under the target and the shadow.
        self.heads: dict[str, list[Any]] = {}
        self.replaced: dict[str, Any] = {}
        # How the per-item reads of an extraction settle its facts (`item_read`).
        self.outcome: Settled = "labelled"


@pytest.fixture
def computed(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """The key reads and the batch and alone writes replaced; each entry's label is
    computed as the server computes it."""
    c = Calls()

    async def key_pairs(identity: Any, keys: Any) -> dict[str, Pair[Any]]:
        out = {}
        for k, rows in c.heads.items():
            shown = [r for r in rows if not r["hidden"]]
            served = max(shown, key=lambda r: r["version"], default=None)
            hidden = tuple(r for r in rows if r["hidden"])
            out[k] = Pair(served=served, hidden=hidden, live=tuple(rows))
        return out

    async def batch(input: MemoryBulkSetInput, **options: Any) -> MemoryBulkSetOutput:
        c.batched.append([e.memory_key for e in input.entries])
        c.batch_options.append(options)
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in input.entries]
        )

    async def memory_set(body: Any, **_: Any) -> Any:
        c.alone.append(body)
        if body.memory_key in c.raises:
            raise c.raises[body.memory_key]
        refusal = c.pinned.get(body.memory_key)
        if refusal is not None and not body.dry_run:
            raise HTTPException(status_code=409, detail=refusal)
        # As memory.set answers: a dry run with version 0 (`_set_dry_run_answer`), a merge
        # with the version drawn before its verdict and the id merged into (`_set_merge`).
        answer = {
            "version": 0 if body.dry_run else 2,
            "memory_id": "m1",
            "conflict_verdict": "",
            "peers": [],
            "next": "",
            "status": "active",
            "retyped_from": "",
            "noop": body.dry_run,
            "dry_run": body.dry_run,
            "ontology_notes": [],
            "_label": None,
            "_refusal": None,
            "_set_chunks": SetChunks(),  # each value here is short
            "_row": {},  # the stored row, which `MemorySetOutput._row` defaults to empty
        }
        if refusal is not None:
            rejected = {"conflict_verdict": "rejected", "next": "verdict=rejected"}
            answer |= {**rejected, "memory_id": refusal["pinned_blocker_id"], "_refusal": refusal}
        return SimpleNamespace(**{**answer, **c.answers.get(body.memory_key, {})})

    async def person_user(*_: Any) -> str:
        return ""

    monkeypatch.setattr(labels, "key_pairs", key_pairs)
    monkeypatch.setattr(labels, "person_user", person_user)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    return c


@pytest.fixture
def calls(computed: Calls, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """`computed` with each entry's label set by its `labels`: `["refused"]` refuses it,
    any other, or a replaced version's label, labels it with r1, and none leaves it plain."""

    async def entry_label(ctx: Any, declared: labels.Declared, *, replaced: Any = None) -> Any:
        if declared.labels == ("refused",):
            return DerivationRequiredError("no derivation", mcp_message="send labels")
        label = R1 if declared.labels or (replaced and replaced[0]) else PLAIN
        return label

    monkeypatch.setattr(labels, "entry_label", entry_label)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: None))
    return computed


@pytest.fixture
def invalid_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """The entry keyed `invalid` has a body its write alone refuses before the write."""
    body_of = bulk_labels._alone_body

    def alone_body(input: Any, entry: Any, label: Any, **options: bool) -> Any:
        if entry.memory_key == "invalid":
            MemorySetInput.model_validate({"org": "acme"})
        return body_of(input, entry, label, **options)

    monkeypatch.setattr(bulk_labels, "_alone_body", alone_body)


def _input(*entries: dict[str, Any]) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(org="acme", namespace="c", agent="a", entries=list(entries))


def _head(
    namespace: str, version: int, entries: tuple[str, ...] = (), *, hidden: bool = False
) -> dict[str, Any]:
    """A key's live version as `labels.key_pairs` reads it, `hidden` from the writer."""
    return {
        "namespace": namespace,
        "version": version,
        "input_namespaces": entries,
        "reach_removed": (),
        "hidden": hidden,
    }


async def test_each_entry_is_answered_in_its_place_with_its_label(calls: Calls) -> None:
    out, found, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
            {"memory_key": "refused", "value": "three", "labels": ["refused"]},
            {"memory_key": "also-plain", "value": "four"},
        ),
        op="memory.bulk_set",
    )
    got = [(r.memory_key, r.version, r.conflict_verdict, r.input_namespaces) for r in out.written]
    assert got == [
        ("plain", 1, "", []),
        ("labelled", 2, "", ["r1"]),
        ("refused", 0, "derivation_required", []),
        ("also-plain", 1, "", []),
    ]
    assert [r.label_checked for r in out.written] == [True, True, None, True]
    assert found == [PLAIN, R1, None, PLAIN]
    # Two entries sent `labels`; the refused one's was not applied.
    assert out.labels_applied == 1
    assert calls.batched == [["plain", "also-plain"]]
    ((body,),) = [calls.alone]
    assert (body.memory_key, body.namespace, body._label) == ("labelled", "c", R1)


async def test_a_plain_entry_over_a_labelled_head_is_written_alone(calls: Calls) -> None:
    """Fails when an entry that declares nothing goes to the batch path over a key whose
    served version is labelled, or whose live version sits in the shadow: the batch would
    store it unlabelled in the namespace and leave the shadow's version live beside it."""
    calls.heads = {
        "labelled-head": [_head("c~derived", 5, ("r1#0",))],
        "hidden-shadow": [_head("c", 7), _head("c~derived", 3)],
        "plain-head": [_head("c", 4)],
    }
    out, found, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "labelled-head", "value": "one"},
            {"memory_key": "hidden-shadow", "value": "two"},
            {"memory_key": "plain-head", "value": "three"},
        ),
        op="memory.bulk_set",
    )
    assert calls.batched == [["plain-head"]]
    assert [b.memory_key for b in calls.alone] == ["labelled-head", "hidden-shadow"]
    assert found[0] == R1 and calls.alone[0]._label == R1
    assert [r.version for r in out.written] == [2, 2, 1]


async def test_a_plain_entry_over_a_version_hidden_from_the_writer_is_written_alone(
    calls: Calls,
) -> None:
    """Fails when an entry that declares nothing goes to the batch path over a key whose
    live version in the namespace is hidden from the writer (a removal it does not hold):
    the batch reads the key with no label scope, so it would compare against that version,
    merge into it or answer `duplicate` on it, where memory.set never compares it."""
    calls.heads = {
        "hidden-head": [_head("c", 4, hidden=True)],
        "served-head": [_head("c", 6)],
    }
    out, found, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "hidden-head", "value": "one"},
            {"memory_key": "served-head", "value": "two"},
        ),
        op="memory.bulk_set",
    )
    assert found == [PLAIN, PLAIN]
    assert calls.batched == [["served-head"]]
    assert [(b.memory_key, b._label) for b in calls.alone] == [("hidden-head", PLAIN)]
    assert [r.version for r in out.written] == [2, 1]


async def test_every_entry_of_a_key_written_alone_is_written_alone_in_order(
    calls: Calls,
) -> None:
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "k", "value": "first", "labels": ["r1"]},
            {"memory_key": "other", "value": "plain"},
            {"memory_key": "k", "value": "second"},
        ),
        op="memory.bulk_set",
    )
    assert calls.batched == [["other"]]
    assert [(b.memory_key, b.value) for b in calls.alone] == [("k", "first"), ("k", "second")]
    assert [r.memory_key for r in out.written] == ["k", "other", "k"]


async def test_keys_are_written_alone_at_once_and_each_keys_entries_in_order(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entries written alone wait on one another whatever their key, which
    a burst of labelled sets would wait on past a client's timeout; when more than
    `labels.ALONE_AT_ONCE` are written at once, or two entries of one key are, which could
    store the earlier over the later; or when the call's lists follow the order the
    writes ended in rather than the request's."""
    answer = write.handle_memory_set
    writing, most, ended = 0, 0, []

    async def slowed(body: Any, **options: Any) -> Any:
        nonlocal writing, most
        writing += 1
        most = max(most, writing)
        await asyncio.sleep(0.05 if body.memory_key == "slow" else 0.01)
        writing -= 1
        ended.append((body.memory_key, body.value))
        return await answer(body, **options)

    monkeypatch.setattr(write, "handle_memory_set", slowed)
    keys = ["slow", *(f"k{i}" for i in range(6)), "slow"]
    calls.answers = dict.fromkeys(keys, {"conflict_verdict": "conflict"})
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            *({"memory_key": k, "value": f"{k}-{i}", "labels": ["r1"]} for i, k in enumerate(keys))
        ),
        op="memory.bulk_set",
    )
    assert most == labels.ALONE_AT_ONCE
    assert [v for k, v in ended if k == "slow"] == ["slow-0", "slow-7"]
    assert ended[0][0] != "slow" and ended[-1] == ("slow", "slow-7")
    # Each key is listed at its first entry in the request, a key sent twice included.
    assert out.conflicted == sorted(keys, key=keys.index)
    assert [r.memory_key for r in out.written] == keys


async def test_a_5xx_fails_the_call_once_the_other_keys_writes_have_ended(
    calls: Calls,
) -> None:
    """Fails when a 5xx of one entry written alone stops another key's write midway, or
    lets a later entry of its own key be written over it."""
    calls.raises = {"down": BackendUnavailableError("down")}
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(
            _input(
                {"memory_key": "down", "value": "first", "labels": ["r1"]},
                {"memory_key": "other", "value": "kept", "labels": ["r1"]},
                {"memory_key": "down", "value": "second"},
            ),
            op="memory.bulk_set",
        )
    assert [(b.memory_key, b.value) for b in calls.alone] == [
        ("down", "first"),
        ("other", "kept"),
    ]


class _KeyRow:
    """A `memory.bulk_set` caller that resends on a 5xx under one idempotency key, and the
    key's row under the Postgres authority: each commit marks it `committed`, a 200 is
    stored, and a repeat gets the stored answer, else what was committed, else runs.
    `pending` and `late` say how a write (its memory key, or "batch") ends once committed:
    not yet published, with its answer known or not, or in the error of a later step. `lost`
    names the writes whose commit's answer is lost, and whether each landed. `held` names the
    keys the batch refuses."""

    def __init__(self, calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
        self.noted: list[idempotency.CommittedRow] = []
        self.landed: list[str] = []
        self.stored: Any = None
        self.pending: dict[str, bool] = {}
        self.late: dict[str, Exception] = {}
        self.lost: dict[str, bool] = {}
        self.held: set[str] = set()
        batch, alone = bulk_set.handle_memory_bulk_set, write.handle_memory_set

        def commit(name: str, keys: list[str], answer: Any) -> Any:
            rows = [
                {"memory_key": k, "memory_id": f"id-{k}", "version": 7 + len(self.noted)}
                for k in keys
            ]
            if self.lost.get(name, True):
                self.landed += keys
            if name in self.lost:
                error = pg.PostgresUnavailableError("gone", outcome_unknown=True)
                idempotency.note_committed(rows, lost=error)
                raise error
            idempotency.note_committed(rows)
            if name in self.late:
                raise self.late[name]
            if name not in self.pending:
                return answer
            return answered(answer if self.pending[name] else None, PublicationPending())

        async def batch_commits(body: Any, **options: Any) -> Any:
            out = await batch(body, **options)
            for r in out.written:
                if r.memory_key in self.held:
                    r.version, r.conflict_verdict = 0, "pinned"
            body._answer[:] = [lambda: out]
            return commit("batch", [r.memory_key for r in out.written if r.version], out)

        async def alone_commits(body: Any, **options: Any) -> Any:
            return commit(body.memory_key, [body.memory_key], await alone(body, **options))

        monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch_commits)
        monkeypatch.setattr(write, "handle_memory_set", alone_commits)

    async def send(self, body: MemoryBulkSetInput) -> dict[str, Any]:
        if self.stored is not None:
            return self.stored
        if self.landed:
            return {"written": list(self.landed), "idempotent_replay": "committed"}
        self.noted = []
        idempotency._committed.set(self.noted)  # as `check_owned` claims the key
        self.stored = (await bulk_labels.handle_memory_bulk_set_op(body)).model_dump()
        return self.stored

    async def call(self, body: MemoryBulkSetInput) -> dict[str, Any]:
        try:
            return await self.send(body)
        except PublicationPending as e:  # never sent again
            return e.to_detail()
        except (HTTPException, LoomServerError, RuntimeError):
            return await self.send(body)


@pytest.mark.parametrize("first", ["plain", "labelled"])
async def test_a_keyed_call_that_committed_names_the_entries_a_5xx_left_out(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Fails when a labelled entry that failed with a 5xx after another entry committed is
    lost: the resend under the same key answers the committed rows alone, as done."""
    calls.raises = {"down": BackendUnavailableError("down"), "bug": RuntimeError("SELECT x")}
    key = _KeyRow(calls, monkeypatch)
    body = _input(
        {"memory_key": "first", "value": "0", **({} if first == "plain" else {"labels": ["r1"]})},
        {"memory_key": "down", "value": "1", "labels": ["r1"]},
        {"memory_key": "down", "value": "2", "labels": ["r1"]},
        {"memory_key": "bug", "value": "3", "labels": ["r1"]},
    )
    out = await key.call(body)
    assert out.get("idempotent_replay") is None
    assert [(r["memory_key"], r["conflict_verdict"]) for r in out["written"]] == [
        ("first", ""),
        ("down", "write_refused"),
        ("down", "write_refused"),
        ("bug", "write_refused"),
    ]
    assert out["written"][0]["version"] and not any(r["version"] for r in out["written"][1:])
    assert out["written"][1]["next"].startswith("BACKEND_UNAVAILABLE: ")
    again = "send it again under another idempotency key"
    codes = ["BACKEND_UNAVAILABLE", "BACKEND_UNAVAILABLE", "INTERNAL_ERROR"]
    assert [r["next"] for r in out["written"][1:]] == [f"{code}: {again}" for code in codes]
    assert all(r["label_checked"] for r in out["written"][1:])
    assert [b.value for b in calls.alone].count("2") == 0  # never written over a failed one
    assert await key.send(body) == out  # the answer is the key's


@pytest.mark.parametrize("pending", ["batch", "labelled"])
@pytest.mark.parametrize("known", [True, False])
async def test_a_keyed_call_not_yet_published_names_the_entries_a_5xx_left_out(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, pending: str, known: bool
) -> None:
    """Fails when such a call answers the 5xx, whose resend replays the commit, or leaves
    the failed entry out of the refusal, also when it does not know what it stored."""
    calls.raises = {"down": RequestDeadlineError("late")}
    key = _KeyRow(calls, monkeypatch)
    key.pending = {pending: known}
    detail = await key.call(
        _input(
            {"memory_key": "plain", "value": "0"},
            {"memory_key": "labelled", "value": "1", "labels": ["r1"]},
            {"memory_key": "down", "value": "2", "labels": ["r1"]},
        )
    )
    assert detail.get("code") == "PUBLICATION_PENDING"
    assert detail["refused_entries"] == [{"index": 2, "key": "down", "reason": "REQUEST_DEADLINE"}]


@pytest.mark.parametrize("lost", [False, True])
async def test_an_entry_after_a_failed_one_of_its_key_counts_error(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """Fails when an entry never sent, since an earlier one of its key failed, ticks nothing
    on `loom.memory.writes`, or the failed one, which its write counts, ticks twice."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    key = _KeyRow(calls, monkeypatch)
    if lost:
        key.lost = {"down": False}
    else:
        calls.raises = {"down": BackendUnavailableError("down")}
    out = await key.call(
        _input(
            {"memory_key": "plain", "value": "0"},
            *({"memory_key": "down", "value": str(n), "labels": ["r1"]} for n in range(3)),
        )
    )
    assert [r["conflict_verdict"] for r in out["written"]] == ["", *["write_refused"] * 3]
    assert counted == ["error"] * 2


async def test_an_entry_whose_person_could_not_be_read_counts_error(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry that fails before its write, which counts its own outcome, ticks
    nothing on `loom.memory.writes`."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))

    async def file_under_person(*_: Any) -> LabelSet:
        raise BackendUnavailableError("people")

    monkeypatch.setattr(labels, "file_under_person", file_under_person)
    entries = [{"memory_key": "plain", "value": "0"}]
    entries += [{"memory_key": "down", "value": "1", "labels": ["r1"]}]
    out = await _KeyRow(calls, monkeypatch).call(_input(*entries))
    assert out["written"][1]["conflict_verdict"] == "write_refused"
    assert counted == ["error"] and not calls.alone


async def test_a_step_that_failed_after_a_commit_is_not_logged_as_a_failed_write(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls.raises = {"down": BackendUnavailableError("down")}
    key = _KeyRow(calls, monkeypatch)
    key.late = {"batch": BackendUnavailableError("graph"), "late": RuntimeError("mark")}
    with caplog.at_level("WARNING", logger=bulk_labels.log.name):
        await key.call(
            _input(
                {"memory_key": "plain", "value": "0"},
                {"memory_key": "late", "value": "1", "labels": ["r1"]},
                {"memory_key": "down", "value": "2", "labels": ["r1"]},
            )
        )
    said = sorted(m.partition(" failed")[0] for m in caplog.messages if " failed" in m)
    assert said == [
        "a labelled entry's write",
        "a step after a bulk write's commit",
        "a step after a labelled entry's commit",
    ]


async def test_an_entry_a_later_step_failed_is_answered_as_stored(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write alone that is committed and then fails in a later step is named as
    not stored, holds back the later entry of its key, or ends the call in a 5xx whose resend
    loses the entry that failed before its commit."""
    calls.raises = {"down": BackendUnavailableError("down")}
    key = _KeyRow(calls, monkeypatch)
    key.late = {"late": RuntimeError("SELECT x")}
    out = await key.call(
        _input(
            {"memory_key": "late", "value": "0", "labels": ["r1"]},
            {"memory_key": "down", "value": "1", "labels": ["r1"]},
            {"memory_key": "late", "value": "2", "labels": ["r1"]},
        )
    )
    first, down, second = out["written"]
    assert (down["memory_key"], down["conflict_verdict"]) == ("down", "write_refused")
    for row in (first, second):
        assert (row["memory_id"], row["conflict_verdict"]) == ("id-late", "")
        assert row["next"] == "stored; a step after the write failed: INTERNAL_ERROR"
        assert row["input_namespaces"] == ["r1"]
    assert (first["version"], second["version"]) == (7, 8)


@pytest.mark.parametrize("fails", [True, False])
async def test_a_batch_a_later_step_failed_writes_the_labelled_entries_first(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Fails when the error of a step after the batch's commit leaves the labelled entries
    unwritten, or ends the call though an entry was not stored: the resend answers the
    committed rows alone."""
    calls.raises = {"down": BackendUnavailableError("down")} if fails else {}
    key = _KeyRow(calls, monkeypatch)
    key.late, key.held = {"batch": BackendUnavailableError("graph")}, {"held"}
    out = await key.call(
        _input(
            {"memory_key": "plain", "value": "0"},
            {"memory_key": "kept", "value": "1", "labels": ["r1"]},
            {"memory_key": "down", "value": "2", "labels": ["r1"]},
            {"memory_key": "held", "value": "3"},
        )
    )
    assert [(r["memory_key"], r["conflict_verdict"]) for r in out["written"]] == [
        ("plain", ""),
        ("kept", ""),
        ("down", "write_refused" if fails else ""),
        ("held", "pinned"),
    ]
    late = "stored; a step after the write failed: BACKEND_UNAVAILABLE"
    assert out["written"][0]["version"] and out["written"][0]["next"] == late


@pytest.mark.parametrize("pending", ["batch", "labelled"])
@pytest.mark.parametrize("known", [True, False])
async def test_the_refusal_names_every_entry_not_stored(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, pending: str, known: bool
) -> None:
    """Fails when the list leaves out an entry that a 5xx, a 4xx, its label or the batch
    refused: the caller sends what the list names, and loses the rest."""
    calls.raises = {
        "down": BackendUnavailableError("down"),
        "quota": HTTPException(429, {"code": "QUOTA_EXCEEDED", "message": "over"}),
    }
    key = _KeyRow(calls, monkeypatch)
    key.pending, key.held = {pending: known}, {"held"}
    detail = await key.call(
        _input(
            {"memory_key": "plain", "value": "0"},
            {"memory_key": "labelled", "value": "1", "labels": ["r1"]},
            {"memory_key": "down", "value": "2", "labels": ["r1"]},
            {"memory_key": "quota", "value": "3", "labels": ["r1"]},
            {"memory_key": "unlabelled", "value": "4", "labels": ["refused"]},
            {"memory_key": "held", "value": "5"},
        )
    )
    assert detail.get("code") == "PUBLICATION_PENDING"
    assert detail["refused_entries"] == [
        {"index": 2, "key": "down", "reason": "BACKEND_UNAVAILABLE"},
        {"index": 3, "key": "quota", "reason": "QUOTA_EXCEEDED"},
        {"index": 4, "key": "unlabelled", "reason": "derivation_required"},
        {"index": 5, "key": "held", "reason": "pinned"},
    ]


@pytest.mark.parametrize("lost", ["batch", "labelled"])
@pytest.mark.parametrize("landed", [True, False])
async def test_an_entry_whose_commits_answer_was_lost_is_named_as_unknown(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, lost: str, landed: bool
) -> None:
    """Fails when an entry that may be stored is answered as not stored, or as stored."""
    key = _KeyRow(calls, monkeypatch)
    key.lost, key.pending = {lost: landed}, {"kept": True}
    body = _input(
        {"memory_key": "plain", "value": "0"},
        {"memory_key": "labelled", "value": "1", "labels": ["r1"]},
        {"memory_key": "labelled", "value": "2", "labels": ["r1"]},
        {"memory_key": "kept", "value": "3", "labels": ["r1"]},
    )
    detail = await key.call(body)
    refused = [(r["index"], r["reason"]) for r in detail["refused_entries"]]
    if lost == "batch":
        assert refused == [(0, "outcome_unknown")]
    else:  # the later entry of the key is not tried
        assert refused == [(1, "outcome_unknown"), (2, "not_tried")]
        assert [b.value for b in calls.alone] == ["1", "3"]
    key.landed, key.pending = [], {}
    written = (await key.call(body))["written"]
    first = written[0 if lost == "batch" else 1]
    assert (first["version"], first["conflict_verdict"]) == (0, "write_refused")
    assert "may be stored. Read its key" in first["next"]
    assert first["next"].endswith("send it again under another idempotency key")
    if lost == "labelled":
        later = written[2]
        assert (later["version"], later["conflict_verdict"]) == (0, "write_refused")
        assert later["next"] == (
            "not tried: an earlier entry of this key has an unknown outcome. "
            "Read the key, then send it again under another idempotency key"
        )
        assert later["label_checked"]


@pytest.mark.parametrize("lost", ["batch", "labelled"])
@pytest.mark.parametrize("landed", [True, False])
async def test_the_one_commit_of_a_call_whose_answer_was_lost_is_settled_by_a_resend(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, lost: str, landed: bool
) -> None:
    """Fails when a call with nothing else to name answers the entry as unknown: the resend
    under the key answers the commit that landed, and runs the call when none did."""
    key = _KeyRow(calls, monkeypatch)
    key.lost = {lost: landed}
    entry = {"memory_key": "plain" if lost == "batch" else lost, "value": "0"}
    body = _input(entry | ({} if lost == "batch" else {"labels": ["r1"]}))
    with pytest.raises(pg.PostgresUnavailableError):
        await key.send(body)
    key.lost = {}
    out = await key.send(body)
    if landed:
        assert out == {"written": [entry["memory_key"]], "idempotent_replay": "committed"}
    else:
        assert out["written"][0]["version"]


async def test_a_follow_up_of_a_published_batch_that_fails_leaves_no_labelled_entry_out(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch's own path raises the error of `_bulk_follow_ups` after its commit. Fails
    when that ends the call before the labelled entry is written."""
    insert = bulk_set._bulk_insert

    async def committed(ch: Any, state: Any) -> None:
        await insert(ch, state)
        idempotency.note_committed(state.memory_rows)

    async def follow_ups(*_: Any) -> None:
        raise BackendUnavailableError("graph")

    bulk_write_stubs(monkeypatch)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", BULK_SET)
    monkeypatch.setattr(bulk_set, "_bulk_insert", committed)
    monkeypatch.setattr(bulk_set, "_bulk_follow_ups", follow_ups)
    idempotency._committed.set([])
    out = await bulk_labels.handle_memory_bulk_set_op(
        _input(
            {"memory_key": "plain", "value": "Deploys run on Friday"},
            {"memory_key": "labelled", "value": "1", "labels": ["r1"]},
        )
    )
    assert [r.memory_key for r in idempotency.committed()] == ["plain"]
    assert out.written[0].version == idempotency.committed()[0].version
    assert out.written[0].next.endswith("a step after the write failed: BACKEND_UNAVAILABLE")
    assert [b.memory_key for b in calls.alone] == ["labelled"]


@pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "no_key"])
@pytest.mark.parametrize(
    ("ends", "outcome"),
    [("before", "created"), ("after", "created"), ("pending", "created"), ("lost", "error")],
)
async def test_a_batch_that_ends_in_an_error_after_its_commit_counts_its_entries_once(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, ends: str, outcome: str, keyed: bool
) -> None:
    """Fails when a batch that a step after its commit ends `before` or `after` it counts its
    entries, one also not yet published, or one whose commit's answer was `lost`, ticks
    nothing or twice on `loom.memory.writes`, whether the call answers it or, with no key,
    raises."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    insert = bulk_set._bulk_insert

    async def committed(ch: Any, state: Any) -> None:
        if ends == "lost":
            error = pg.PostgresUnavailableError("gone", outcome_unknown=True)
            if keyed:
                idempotency.note_committed(state.memory_rows, lost=error)
            raise error
        await insert(ch, state)
        if ends == "pending":
            state.unpublished = PublicationPending()
        if keyed:
            idempotency.note_committed(state.memory_rows)

    async def follow_ups(_ch: Any, _input: Any, state: Any, *_: Any) -> None:
        if ends == "after":
            bulk_set._bulk_record_write_metrics(state)
        raise BackendUnavailableError("graph")

    bulk_write_stubs(monkeypatch)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", BULK_SET)
    monkeypatch.setattr(bulk_set, "_bulk_insert", committed)
    monkeypatch.setattr(bulk_set, "_bulk_follow_ups", follow_ups)
    idempotency._committed.set([])
    body = _input({"memory_key": "plain", "value": "Deploys run on Friday"})
    ended = (BackendUnavailableError, PublicationPending, pg.PostgresUnavailableError)
    with contextlib.suppress(*ended):
        await bulk_labels.handle_memory_bulk_set_op(body)
    assert counted == [outcome]


@pytest.mark.parametrize("dry_run", [False, True])
async def test_an_entry_never_sent_counts_in_a_call_that_raises(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Fails when a call with no key, which answers the 5xx itself, leaves the entries after
    the failed one of its key uncounted, or a dry run counts them."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    calls.raises = {"down": BackendUnavailableError("down")}
    down = [{"memory_key": "down", "value": str(n), "labels": ["r1"]} for n in range(3)]
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(_input(*down), op="memory.bulk_set", dry_run=dry_run)
    assert counted == ([] if dry_run else ["error"] * 2)


@pytest.mark.parametrize(
    ("fails", "keyed"),
    [("publication", True), ("publication", False), ("documents", False), ("lock", False)],
)
async def test_a_batch_whose_rows_are_in_counts_them_when_its_landing_fails(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, fails: str, keyed: bool
) -> None:
    """Fails when a batch whose rows are stored counts nothing, or `error`, because a later
    step of the insert raised: the poll for its publication under Postgres, the insert of
    its search documents on ClickHouse, the end of a lock held around the insert."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    insert, commit_enabled = bulk_set._bulk_insert, fails == "publication"

    async def commit(state: Any, *_: Any) -> Any:
        if keyed:
            idempotency.note_committed(state.memory_rows)
        return SimpleNamespace(seqs=[("o", "n", 1)], due=0.0, deadline=time.monotonic() + 5)

    async def down(*_: Any, **__: Any) -> Any:
        raise pg.PostgresUnavailableError("gone")

    @contextlib.asynccontextmanager
    async def lost_lock() -> Any:
        yield
        await down()

    async def pairs(_ch: Any, _input: Any, _state: Any, locks: Any) -> list[Any]:
        await locks.enter_async_context(lost_lock())
        return []

    async def reach(_state: Any) -> list[Any]:
        return []

    async def under(ch: Any, state: Any) -> None:
        with monkeypatch.context() as m:
            m.setattr(pg, "enabled", lambda: commit_enabled)
            await insert(ch, state)

    bulk_write_stubs(monkeypatch)
    if fails == "publication":
        monkeypatch.setattr(bulk_set, "_reach_of", reach)
        monkeypatch.setattr(bulk_set, "_commit_batch", commit)
        monkeypatch.setattr(pg_memory, "owing", down)
    elif fails == "lock":
        monkeypatch.setattr(bulk_set, "_bulk_intra_batch_pairs", pairs)
    else:
        monkeypatch.setattr("server.memory.store.insert_embedding_rows", down)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", BULK_SET)
    monkeypatch.setattr(bulk_set, "_bulk_insert", under)
    idempotency._committed.set([])
    body = _input({"memory_key": "plain", "value": "Deploys run on Friday"})
    with contextlib.nullcontext() if keyed else pytest.raises(pg.PostgresUnavailableError):
        await bulk_labels.handle_memory_bulk_set_op(body)
    assert counted == ["created"]


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_labelled_entry_counts_when_the_batch_before_it_raises(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Fails when an entry not sent, since the batch before it ended the call, counts
    nothing, or counts on a dry run."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))

    async def down(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("down")

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", down)
    body = _input(
        {"memory_key": "plain", "value": "1"},
        {"memory_key": "labelled", "value": "2", "labels": ["r1"]},
    )
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(body, op="memory.bulk_set", dry_run=dry_run)
    assert calls.alone == [] and counted == ([] if dry_run else ["error"])


async def test_a_refused_entry_counts_in_a_call_that_raises(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call with no key, which answers the 5xx of a labelled entry itself,
    leaves an entry refused for its label uncounted."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    calls.raises = {"down": BackendUnavailableError("down")}
    body = _input(
        {"memory_key": "refused", "value": "1", "labels": ["refused"]},
        {"memory_key": "down", "value": "2", "labels": ["r1"]},
    )
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(body, op="memory.bulk_set")
    assert counted == ["rejected"]  # the write alone, a stand-in here, counts its own


async def test_a_keyed_call_that_committed_nothing_answers_the_5xx(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call whose resend runs again answers a passing failure as refused."""
    calls.raises = {"down": BackendUnavailableError("down")}
    key = _KeyRow(calls, monkeypatch)
    with pytest.raises(BackendUnavailableError):
        await key.send(_input({"memory_key": "down", "value": "1", "labels": ["r1"]}))


@pytest.mark.parametrize("op", ["memory.bulk_set", "memory.import"])
async def test_an_entry_written_alone_is_audited_as_its_call(calls: Calls, op: str) -> None:
    """Fails when an entry written alone for its label is audited as a memory.set, an op
    its writer never called."""
    await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}), op=op
    )
    assert calls.alone[0]._audited_as == op


async def test_a_batch_entry_carries_its_label_to_the_calls_audit_row(calls: Calls) -> None:
    """Fails when an entry the batch writes reaches it without its label, which the
    batch's audit row records."""
    body = _input({"memory_key": "plain", "value": "one"})
    await bulk_labels.write_labelled(body, op="memory.bulk_set")
    assert body.entries[0]._label == PLAIN


async def test_the_batchs_audit_row_carries_the_label_of_every_row_it_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the batch's audit row takes its labels only from the rows it names: it
    names the first `labels.AUDITED_ENTRIES` stored rows and counts them all, so a row past
    them that carries a removal (a revision keeps its head's) would be counted to every
    reader of the namespace, a reader the removal hides included."""
    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row["subject"])

    monkeypatch.setattr(audit, "emit", emit)
    named = labels.AUDITED_ENTRIES
    removed = {"input_namespaces": [], "label_set_id": 0, "reach_removed": ["fin#0:default"]}

    def row(i: int, **label: Any) -> dict[str, Any]:
        return {
            "namespace": "n",
            "memory_key": f"k{i}",
            "memory_id": f"m{i}",
            "content_sha256": f"{i:064x}",
            **label,
        }

    rows = [row(i) for i in range(named)] + [row(i, **removed) for i in range(named, named + 50)]
    scope = SimpleNamespace(org="o", namespace="n", entries=[])
    await bulk_set._audit_bulk_write(scope, rows, BulkVerdictPlan())
    (subject,) = emitted
    assert (subject["count"], len(subject["memory_keys"])) == (named + 50, named)
    assert subject[audit_label.FIELD] == [{"namespace": "n", **removed}]


async def test_a_dry_run_writes_each_entry_alone_as_a_dry_run(calls: Calls) -> None:
    """Fails when an entry of a dry run is written alone as a real write, which stores its
    label state and its row."""
    await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}),
        op="memory.bulk_set",
        dry_run=True,
    )
    assert calls.alone[0].dry_run is True


@pytest.mark.usefixtures("computed")
@pytest.mark.parametrize(("dry_run", "counted"), [(True, []), (False, ["memory.import"])])
async def test_an_undeclared_entry_is_counted_only_when_the_import_is_no_dry_run(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, counted: list[str]
) -> None:
    """Fails when the refusal of a dry run's entry that declares nothing after its bot read
    nothing counts on loom.write.derivation_missing as a refused write it never was:
    `loom memory import --dry-run` comes before the import, which would count it twice."""

    async def read_nothing(
        ctx: labels.WriteContext, *_: Any, **__: Any
    ) -> tuple[Evidence, TargetFacts, ItemEvidence]:
        return Evidence(), TargetFacts(ctx.target), ItemEvidence()

    missing: list[str] = []
    monkeypatch.setattr(labels.run_reads, "principal", lambda auth: BOT)
    monkeypatch.setattr(labels, "_evidence", read_nothing)
    monkeypatch.setattr(labels.metrics, "count_write_derivation_missing", missing.append)
    out, found, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "k", "value": "one"}), op="memory.import", dry_run=dry_run
    )
    assert ([r.conflict_verdict for r in out.written], found) == (["derivation_required"], [None])
    assert missing == counted


async def test_a_dry_run_of_a_write_alone_answers_as_the_batch_dry_run_does(
    calls: Calls,
) -> None:
    """Fails when a dry run answers an entry written alone with the version 0 memory.set
    answers every dry run with, which an import reads as a key that holds the text already
    where the real run writes it, or answers a merge with an id."""
    calls.answers = {"merge": {"conflict_verdict": "merge", "memory_id": "m-peer"}}
    out, _, _ = await bulk_labels.write_labelled(
        _input(*({"memory_key": k, "value": k, "labels": ["r1"]} for k in ("new", *calls.answers))),
        op="memory.bulk_set",
        dry_run=True,
    )
    new, merge = out.written
    assert new.version > 0 and new.memory_id == "m1"
    assert (merge.version, merge.memory_id) == (0, "")
    assert out.merged == ["merge"]


_PINNED_KEY = {
    "code": "PINNED_CONFLICT",
    "message": "pinned",
    "pinned_blocker_id": "m0",
    "memory_key": "pinned",
}
_PINNED_PEER = {"code": "PINNED_CONFLICT", "message": "close", "pinned_blocker_id": "m9"}


async def test_a_dry_run_answers_a_pinned_key_or_peer_as_the_write_refuses_it(
    calls: Calls,
) -> None:
    """Fails when a dry run answers an entry written alone over its own pinned row as
    memory.set's `rejected` verdict, a pinned peer's, where the real run answers the 409
    as `pinned` with its blocker; or answers a pinned peer without the blocker the real
    run names."""
    calls.pinned = {"pinned": _PINNED_KEY, "near-pin": _PINNED_PEER}

    async def run(dry_run: bool) -> MemoryBulkSetOutput:
        entries = ({"memory_key": k, "value": k, "labels": ["r1"]} for k in calls.pinned)
        out, _, _ = await bulk_labels.write_labelled(
            _input(*entries), op="memory.bulk_set", dry_run=dry_run
        )
        return out

    dry, real = [await run(d) for d in (True, False)]
    assert dry.written == real.written
    got = [(r.version, r.memory_id, r.conflict_verdict, r.pinned_blocker_id) for r in dry.written]
    assert got == [(0, "", "pinned", "m0"), (0, "", "rejected", "m9")]
    lists = [(o.skipped_pinned, o.rejected_pinned) for o in (dry, real)]
    assert lists == [(["pinned"], ["near-pin"])] * 2


@pytest.mark.parametrize("reinforce", [True, False])
async def test_the_calls_reinforce_reaches_the_batch_and_each_write_alone(
    calls: Calls, reinforce: bool
) -> None:
    """Fails when a merge of an entry written alone reinforces the row merged into for a
    call that reinforces nothing (an import, which a re-run would reinforce again)."""
    await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
        ),
        op="memory.import",
        reinforce=reinforce,
    )
    assert calls.batch_options[0]["reinforce"] is reinforce
    assert calls.alone[0]._reinforce is reinforce


async def test_an_entry_written_alone_waits_for_its_verdict(calls: Calls) -> None:
    """Fails when a new key written alone answers before its verdict: the batch answers
    every entry's verdict, and a merge found after the answer would reinforce its row for an
    import, which reinforces nothing."""
    await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}),
        op="memory.import",
        reinforce=False,
    )
    assert calls.alone[0].wait_for_verdict is True


async def test_an_entry_written_alone_is_listed_where_the_batch_lists_its_verdict(
    calls: Calls,
) -> None:
    """Fails when a labelled entry the review rule stores as a proposal, or that merges,
    conflicts or is retyped, is left out of the call's lists an import reads."""
    calls.answers = {
        "proposal": {"status": "proposed"},
        "merge": {"conflict_verdict": "merge", "memory_id": "m-peer", "noop": True},
        "conflict": {"conflict_verdict": "conflict", "status": "conflicted"},
        "duplicate": {"conflict_verdict": "duplicate", "status": "duplicate"},
        "retyped": {"retyped_from": "procedural"},
    }
    out, _, _ = await bulk_labels.write_labelled(
        _input(*({"memory_key": k, "value": k, "labels": ["r1"]} for k in calls.answers)),
        op="memory.bulk_set",
    )
    assert out.proposed == ["proposal"]
    assert (out.merged, out.conflicted, out.duplicates, out.retyped) == (
        ["merge"],
        ["conflict"],
        ["duplicate"],
        ["retyped"],
    )
    # A merge stored no row: no version, and not the id of the row it merged into.
    merged = next(r for r in out.written if r.memory_key == "merge")
    assert (merged.version, merged.memory_id) == (0, "")
    assert all(r.version == 2 for r in out.written if r.memory_key != "merge")


async def test_an_entry_written_alone_answers_its_notes_and_counts_its_types(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry written alone drops the ontology notes its write answered, or
    when the call's `types_resolved` leaves out the types that write stored."""
    note = OntologyNote(kind="entity_type", name="srv", reason="type_unregistered", text="t")

    async def typed(body: Any, **_: Any) -> MemorySetOutput:
        out = MemorySetOutput(version=2, memory_id="m1", ontology_notes=[note])
        out._states_facts, out._types_resolved = True, 1  # `api`: `srv` names no type
        return out

    monkeypatch.setattr(write, "handle_memory_set", typed)
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {
                "memory_key": "labelled",
                "value": "one",
                "labels": ["r1"],
                "entities": ["api", "db"],
                "entity_types": {"api": "service", "db": "srv"},
            },
            {"memory_key": "plain", "value": "two"},
        ),
        op="memory.bulk_set",
    )
    assert out.written[0].ontology_notes == [note]
    assert out.types_resolved == 1


async def test_an_entry_written_alone_carries_its_rows_label_columns_off_the_wire(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry written alone, or a capture's state read back from it, drops the
    `label_set_id` and `reach_removed` of the row its write stored, by which a failed
    evidence link's repair tells whether a later version still stands for it; neither is
    answered on the wire."""
    from server.memory.app import pipeline
    from server.memory.app.pipeline_state import WorkflowState

    async def stored(body: Any, **_: Any) -> MemorySetOutput:
        out = MemorySetOutput(version=2, memory_id="m1")
        out._row = {"label_set_id": 41, "reach_removed": ["e2#0:everyone", "e1#0:everyone"]}
        return out

    monkeypatch.setattr(write, "handle_memory_set", stored)
    out, _, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "one", "labels": ["r1"]}),
        op="memory.bulk_set",
    )
    (entry,) = out.written
    label = (41, ("e1#0:everyone", "e2#0:everyone"))
    assert entry._stored_label == label
    assert "label_set_id" not in entry.model_dump() and "_stored_label" not in entry.model_dump()
    state = WorkflowState()
    pipeline._record_bulk_out(state, out)
    assert state.stored_labels == {"m1": label}


async def test_the_lists_name_the_batchs_and_the_alone_entries_in_request_order(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the keys of the entries written alone are listed after the batch's, or
    by the order of a batch list that is not the request's, or when a required suite's
    hold of an entry written alone fails the call: each list names its keys in request
    order, whichever path wrote them."""

    async def batch(input: MemoryBulkSetInput, **_: Any) -> MemoryBulkSetOutput:
        keys = [e.memory_key for e in input.entries]
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=k, version=1) for k in keys],
            proposed=keys,
            # As the batch appends the keys a refused retirement flagged.
            conflicted=keys[::-1],
            skipped_checks_required=[ChecksHeld(memory_key=k, suite="s", revision=1) for k in keys],
        )

    held = Held("c", "s", 1, "unchecked", 0, 0, 0, "sha-c", high=False, identity=())
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    calls.answers = {"a": {"status": "proposed", "conflict_verdict": "conflict"}}
    calls.raises = {"c": ChecksRequiredError([held])}
    # `a` and `c` are written alone, `b` and `d` by the batch.
    entries = ({"memory_key": k, "value": k, "labels": ["r1"] if k in "ac" else []} for k in "abcd")
    out, _, _ = await bulk_labels.write_labelled(_input(*entries), op="memory.bulk_set")
    assert out.proposed == ["a", "b", "d"]
    assert out.conflicted == ["a", "b", "d"]
    assert [(h.memory_key, h.content_sha256) for h in out.skipped_checks_required] == [
        ("b", ""),
        ("c", "sha-c"),
        ("d", ""),
    ]
    assert [r.conflict_verdict for r in out.written] == ["conflict", "", "checks_required", ""]


@pytest.mark.parametrize("reinforce", [True, False])
async def test_a_merge_reinforces_the_row_merged_into_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, reinforce: bool
) -> None:
    """Fails when memory.set's merge reinforces the row merged into for a write that asks
    for none (`_reinforce`), as an import's entry written alone does."""
    import server.memory.store as memory_repo
    from server.memory.app import conflicts, set_commit

    stored = SimpleNamespace(
        memory_id="m0",
        memory_key="k",
        value="v",
        agent="a",
        user_id="-",
        session_id="-",
        evidence_count=1,
        reinforcement_count=1,
        valid_at=None,
    )
    reinforced: list[str] = []

    async def get_by_id(*_: Any, **__: Any) -> Any:
        return stored

    async def reinforce_peer(_input: Any, memory_id: str, **_: Any) -> None:
        reinforced.append(memory_id)

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(conflicts, "auto_reinforce_peer", reinforce_peer)
    monkeypatch.setattr(set_commit, "record_drop", lambda *_, **__: None)
    body = MemorySetInput(org="acme", namespace="c", agent="a", memory_key="k", value="v")
    body._reinforce = reinforce
    w = SimpleNamespace(
        input=body,
        retyped_from="",
        version=1,
        new_sha="sha",
        stored_apart=False,
        noted=Noted([], None),
    )
    verdict = SimpleNamespace(existing_memory_id="m0", merge_scope="", peers=[], refines=[])
    out = await set_commit._set_merge(w, None, None, verdict, [])
    assert (out.conflict_verdict, out.memory_id) == ("merge", "m0")
    assert reinforced == (["m0"] if reinforce else [])


@pytest.fixture
def importing(calls: Calls, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """memory.import over `calls`, its keys holding nothing yet and the category `pets`
    registered; the category links it stores."""
    from server.memory.app import memory_import
    from server.memory.store import categories
    from server.observability import audit

    linked: list[tuple[str, str]] = []

    async def registered_ids(org: str, namespace: str, names: list[str]) -> dict[str, str]:
        return {"pets": "cat-1"} if "pets" in names else {}

    async def link_states(*_: Any) -> dict[tuple[str, str], bool]:
        return {}

    async def link(org: str, namespace: str, links: list[tuple[str, str]]) -> None:
        linked.extend(links)

    async def key_heads(*_: Any) -> list[dict[str, Any]]:
        return []

    async def emit(*_: Any, **__: Any) -> str:
        return ""

    monkeypatch.setattr(memory_import, "request_scope", lambda: SimpleNamespace(narrowed=False))
    monkeypatch.setattr(memory_import, "_key_heads", key_heads)
    monkeypatch.setattr(categories, "registered_ids", registered_ids)
    monkeypatch.setattr(categories, "link_states", link_states)
    monkeypatch.setattr(categories, "link", link)
    monkeypatch.setattr(audit, "emit", emit)
    return linked


async def test_an_import_entry_written_alone_that_merges_is_held_and_links_nothing(
    calls: Calls, importing: list[tuple[str, str]]
) -> None:
    """Fails when an import entry written alone for its label answers `written` for a
    merge, which memory.set answers with the version it drew before the verdict: the
    entry would count among the written and link its category to a key that holds no row."""
    from server.memory.api.models_import import MemoryImportInput
    from server.memory.app.memory_import import handle_memory_import
    from server.memory.domain.import_keys import import_key

    item = {"value": "Dog is Biscuit.", "labels": ["r1"], "category": "pets"}
    calls.answers = {import_key(item["value"]): {"conflict_verdict": "merge", "noop": True}}
    out = await handle_memory_import(
        MemoryImportInput(org="acme", namespace="c", agent="a", entries=[item])
    )
    (result,) = out.results
    assert (result.outcome, result.reason, result.note) == ("held", "merge", "category_not_linked")
    assert out.totals.written == 0 and importing == []
    assert calls.alone[0]._reinforce is False


async def test_an_import_dry_run_answers_a_write_alone_as_the_real_run_does(
    calls: Calls, importing: list[tuple[str, str]]
) -> None:
    """Fails when a dry run answers an entry written alone for its label `skipped`
    `unchanged` (memory.set answers every dry run with version 0) where the real run
    writes it, notes its category apart from the real run's, or answers an entry over its
    key's own pinned row `pinned_peer` where the real run answers `pinned`."""
    from server.memory.api.models_import import MemoryImportInput
    from server.memory.app.memory_import import handle_memory_import
    from server.memory.domain.import_keys import import_key

    pinned = "Cat is Mochi."
    calls.pinned = {import_key(pinned): {**_PINNED_KEY, "memory_key": import_key(pinned)}}

    def run(dry_run: bool) -> MemoryImportInput:
        return MemoryImportInput(
            org="acme",
            namespace="c",
            agent="a",
            entries=[
                {"value": "Dog is Biscuit.", "labels": ["r1"], "category": "pets"},
                {"value": pinned, "labels": ["r1"]},
            ],
            dry_run=dry_run,
        )

    dry, real = [await handle_memory_import(run(d)) for d in (True, False)]
    answered = [[(r.outcome, r.reason, r.note) for r in o.results] for o in (dry, real)]
    assert answered == [[("written", "", ""), ("refused", "pinned", "")]] * 2
    assert len(importing) == 1  # the real run's link alone


@pytest.mark.usefixtures("invalid_body")
async def test_any_other_4xx_of_a_write_alone_answers_its_entry(calls: Calls) -> None:
    """Fails when a refusal of a labelled entry's own write that the batch answers for the
    whole call (a quota, an invalid field) fails the call after the other entries were
    stored, or when a 5xx is answered on the entry."""
    calls.raises = {
        "over-quota": QuotaExceededError("memories", 10, 10, 1, "2026-01-01T00:00:00+00:00")
    }
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "over-quota", "value": "two", "labels": ["r1"]},
            {"memory_key": "invalid", "value": "three", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
    )
    _, quota, invalid = out.written
    assert (quota.version, quota.conflict_verdict) == (0, "write_refused")
    # A refused entry stored no row, so it names no namespace of its label.
    assert quota.next.startswith("QUOTA_EXCEEDED: ") and quota.input_namespaces == []
    assert invalid.conflict_verdict == "write_refused"
    assert invalid.next.startswith("VALIDATION_FAILED: namespace: Field required")
    assert invalid.input_namespaces == []
    assert [b.memory_key for b in calls.alone] == ["over-quota"]
    calls.raises = {"down": BackendUnavailableError("down")}
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(
            _input({"memory_key": "down", "value": "one", "labels": ["r1"]}),
            op="memory.bulk_set",
        )


async def test_the_kept_limit_answers_one_reason_whichever_settle_reaches_it(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry written alone whose settle over the version it revises passes
    `kept_label_max_items` is answered `write_refused`, where an entry whose own reads
    pass it is answered `per_item_label_over_limit`."""
    calls.raises = {"revised": PerItemLabelOverLimitError(cause="kept_limit")}
    entry_label = labels.entry_label

    async def wide(ctx: Any, declared: labels.Declared, **kw: Any) -> Any:
        if declared.labels == ("wide",):
            return PerItemLabelOverLimitError(cause="kept_limit")
        return await entry_label(ctx, declared, **kw)

    monkeypatch.setattr(labels, "entry_label", wide)
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "own", "value": "one", "labels": ["wide"]},
            {"memory_key": "revised", "value": "two", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
    )
    for r in out.written:
        assert (r.version, r.conflict_verdict) == (0, "per_item_label_over_limit"), r
        assert r.next == PER_ITEM_OVER_KEPT_LIMIT_TEXT
    assert [b.memory_key for b in calls.alone] == ["revised"]


async def test_each_entry_to_write_alone_past_the_bound_is_refused_on_its_own(
    calls: Calls,
) -> None:
    """Fails when entries past the bound on writes alone refuse the whole call (a refusal
    no memory.set answers, which a coalesced burst of sets would all raise), when they
    are written, or when a later entry of a key whose first entry was written lands past
    the bound unrefused."""
    labelled = [
        {"memory_key": f"k{i}", "value": "v", "labels": ["r1"]} for i in range(labels.ALONE_MAX)
    ]
    out, found, _ = await bulk_labels.write_labelled(
        _input(
            *labelled,
            {"memory_key": "plain", "value": "p"},
            {"memory_key": "past", "value": "v", "labels": ["r1"]},
            {"memory_key": "k0", "value": "again"},
        ),
        op="memory.bulk_set",
    )
    assert calls.batched == [["plain"]]
    assert [b.memory_key for b in calls.alone] == [e["memory_key"] for e in labelled]
    *written, plain, past, again = out.written
    assert all(r.version == 2 for r in written) and plain.version == 1
    for r in (past, again):
        assert (r.version, r.conflict_verdict) == (0, "labelled_entries_over_limit")
        assert r.next == labels.past_alone_max().message
    assert [r.memory_key for r in out.written[-2:]] == ["past", "k0"]
    assert found[-2] == R1 and out.labels_applied == labels.ALONE_MAX + 1


@pytest.mark.usefixtures("invalid_body")
@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry run"])
async def test_an_entry_refused_before_a_write_counts_rejected_once(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Fails when an entry that reaches neither the batch path nor a write that counts it
    ticks nothing on `loom.memory.writes`: one refused for its label, one whose body the
    write alone rejects, one whose label is for a person the request's user is not, one
    past the bound on writes alone; when an entry one of the two paths wrote is counted
    here again; or when a dry run ticks."""
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: counted.append(outcome))
    monkeypatch.setattr(labels, "ALONE_MAX", 3)

    async def file_under_person(_ctx: Any, label: LabelSet, body: Any) -> LabelSet:
        if body.memory_key == "for_another":
            raise ValidationError(labels.PERSON_ENTRY_USER_TEXT, reason="person_entry_user")
        return label

    monkeypatch.setattr(labels, "file_under_person", file_under_person)
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
            {"memory_key": "refused", "value": "three", "labels": ["refused"]},
            {"memory_key": "invalid", "value": "four", "labels": ["r1"]},
            {"memory_key": "for_another", "value": "five", "labels": ["r1"]},
            {"memory_key": "past", "value": "six", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
        dry_run=dry_run,
    )
    assert [r.conflict_verdict for r in out.written] == [
        "",
        "",
        "derivation_required",
        "write_refused",
        "person_entry_user",
        "labelled_entries_over_limit",
    ]
    assert [b.memory_key for b in calls.alone] == ["labelled"]
    assert counted == ([] if dry_run else ["rejected"] * 4)


async def test_a_refused_entry_names_only_mcp_fields_over_mcp(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(labels, "call_transport", lambda: "mcp")
    out, _, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "refused", "value": "one", "labels": ["refused"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "send labels"
    monkeypatch.setattr(labels, "call_transport", lambda: "http")
    out, _, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "refused", "value": "one", "labels": ["refused"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "no derivation"


async def test_a_field_the_write_alone_drops_is_named_only_when_set(calls: Calls) -> None:
    """Fails when an entry written alone leaves out a field it set that the write alone
    drops, or names one sent at its default, as an extraction sends every such field."""
    unset = {
        "concepts": [],
        "derived": [],
        "question_topic": "",
        "temporal_anchor": None,
        "temporal_confidence": 0.0,
        "topics": [],
    }
    out, _, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "set", "value": "two", "labels": ["r1"], **unset, "topics": ["x"]},
            {"memory_key": "unset", "value": "three", "labels": ["r1"], **unset},
        ),
        op="memory.bulk_set",
    )
    assert [r.next for r in out.written] == ["stored alone for its label, without topics", ""]


@pytest.mark.parametrize(
    ("call", "setting", "said"),
    [
        ({"contextualize": True}, False, "contextualize, topics"),
        ({}, True, "detect_updates, topics"),
        ({"detect_updates": True}, False, "detect_updates, topics"),
        ({"detect_updates": False}, True, "topics"),
    ],
)
async def test_a_call_option_the_write_alone_skips_is_named(
    calls: Calls,
    monkeypatch: pytest.MonkeyPatch,
    call: dict[str, Any],
    setting: bool,
    said: str,
) -> None:
    """Fails when an entry written alone drops the call's context line or value-update
    detection, which the batch would run, without saying so."""
    monkeypatch.setattr(settings, "memory_extract_value_updates", setting)
    entry = {"memory_key": "labelled", "value": "two", "labels": ["r1"], "topics": ["x"]}
    body = MemoryBulkSetInput(org="acme", namespace="c", agent="a", entries=[entry], **call)
    out, _, _ = await bulk_labels.write_labelled(body, op="memory.bulk_set")
    assert out.written[0].next == f"stored alone for its label, without {said}"


async def test_the_pair_read_takes_each_key_under_both_names_and_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bulk write's read of its keys' live versions reads a value or another
    column a label is not decided by, misses the shadow, or serves a version the
    request's label scope does not admit."""
    from server.core import label_scope
    from server.memory.store import Identity, reads

    sent: list[tuple[str, dict[str, Any]]] = []
    stored = {
        ("c", "k"): {"namespace": "c", "version": 3, "reach_removed": ["r9#0"]},
        ("c~derived", "k"): {"namespace": "c~derived", "version": 2, "label_set_id": 7},
        ("c", "j"): {"namespace": "c", "version": 1},
    }

    class _Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return [
                {"org": org, "agent": a, "user_id": u, "session_id": s, "memory_key": key}
                | stored[(ns, key)]
                for org, ns, a, u, s, key in params["keys"]
                if (ns, key) in stored
            ]

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=("c",), unheld={"c": ("r9#0",)}, shadows={"c~derived": (7,)}
        )

    monkeypatch.setattr(reads, "_default_client", lambda: _Client())
    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "scope", scope)
    identity = Identity(org="acme", namespace="c", agent="a", user_id="-", session_id="-")
    pairs = await labels.key_pairs(identity, ["k", "j", "k"])
    ((sql, params),) = sent
    assert "value" not in sql.split("FROM")[0] and "SETTINGS select_sequential" in sql
    assert sorted((ns, key) for _, ns, *_, key in params["keys"]) == [
        ("c", "j"),
        ("c", "k"),
        ("c~derived", "j"),
        ("c~derived", "k"),
    ]
    k, j = pairs["k"], pairs["j"]
    assert k.served is not None and k.served["namespace"] == "c~derived"
    assert [r["namespace"] for r in k.hidden] == ["c"]
    assert j.served is not None and j.hidden == () and set(pairs) == {"k", "j"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_pair_read_serves_the_writer_its_own_head_of_a_set_read_on_its_own_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bulk write's read of its keys' live versions on clickhouse-local, under a scope
    that reads set 7 of the shadow on the writer's own rows alone (`LabelScope.own_only`):
    the writer's own head there is served over the key's head under the target, as
    `key_pair` serves it, and another writer's head of that set is hidden. Fails when the
    label heads carry no writer, which hides the writer's own head too."""
    from server.core import label_scope, per_item_scope
    from server.memory.store import Identity, reads

    def head(key: str, namespace: str, actor: str, label: int = 0) -> dict[str, Any]:
        return {
            "org": "acme", "namespace": namespace, "agent": "a", "user_id": "-",
            "session_id": "-", "memory_key": key, "version": 2 if label else 1,
            "actor": actor, "label_set_id": label, "input_namespaces": ["r1#0"] if label else [],
        }  # fmt: skip

    rows = [
        *(head(key, "c", "sa:y") for key in ("mine", "theirs")),
        head("mine", "c~derived", "sa:x", 7),
        head("theirs", "c~derived", "sa:y", 7),
    ]
    ch = LocalCH(ddl("memory"), insert_sql("loom.memory", rows))
    own = {"c~derived": frozenset({7})}

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("c",), own_only=own, own_actor="sa:x", loaded=own)

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "scope", scope)
    facts = per_item_scope.RequestFacts(op="memory.bulk_set", transport="http", own_actor="sa:x")
    identity = Identity(org="acme", namespace="c", agent="a", user_id="-", session_id="-")
    with per_item_scope.bound(per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)):
        pairs = await labels.key_pairs(identity, ["mine", "theirs"])
    mine, theirs = pairs["mine"], pairs["theirs"]
    assert mine.served is not None and mine.served["namespace"] == "c~derived"
    assert mine.hidden == ()
    assert theirs.served is not None and theirs.served["namespace"] == "c"
    assert [(r["namespace"], r["actor"]) for r in theirs.hidden] == [("c~derived", "sa:y")]


async def test_each_write_alone_settles_inside_the_calls_one_read(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the writes alone run outside the call's `one_call`: each one's settle
    over the version it revises would read the target's readers, the items' checks and
    their item set again, once per entry, where the entries' labels read them once."""
    reads: list[str] = []

    async def read_readers() -> frozenset[str]:
        reads.append("readers")
        return frozenset()

    entry_label, memory_set = labels.entry_label, write.handle_memory_set

    async def labelled(ctx: Any, declared: labels.Declared, **kw: Any) -> Any:
        await labels._once(("readers", "acme", "c"), read_readers)
        return await entry_label(ctx, declared, **kw)

    async def settled(body: Any, **kw: Any) -> Any:
        await labels._once(("readers", "acme", "c"), read_readers)
        return await memory_set(body, **kw)

    monkeypatch.setattr(labels, "entry_label", labelled)
    monkeypatch.setattr(write, "handle_memory_set", settled)
    await bulk_labels.write_labelled(
        _input(
            {"memory_key": "a", "value": "one", "labels": ["r1"]},
            {"memory_key": "b", "value": "two", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
    )
    assert [b.memory_key for b in calls.alone] == ["a", "b"] and reads == ["readers"]


# A restricted item a bot read for the request, under its token run's key.
ITEM = ItemRef("acl-" + "ab" * 12, "https://docs.example.com/1")
ITEM_READ = ItemEntry(ITEM, "", "", "", datetime(2026, 1, 1), "tok:jti-x::")


@pytest.fixture
def item_read(computed: Calls, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """`computed` for a bot whose request read `ITEM`: each fact of an extraction
    (`memory.set_from_messages`, `per_item_only`) takes its label from that read alone, as
    the server computes it, settled as `calls.outcome` says (`labels._settle`)."""

    async def item_reads(ctx: Any, p: Any) -> ItemEvidence:
        return ItemEvidence(entries=(ITEM_READ,))

    async def settle(ctx: Any, items: Any, person: str, *_: Any) -> Resolved:
        return Resolved(computed.outcome, items, person, "derived_from_mirror")

    async def item_set_for(org: str, items: Any) -> int:
        return 7

    monkeypatch.setattr(labels.run_reads, "principal", lambda auth: BOT)
    monkeypatch.setattr(labels, "_item_reads", item_reads)
    monkeypatch.setattr(labels, "_settle", settle)
    monkeypatch.setattr(labels, "item_set_for", item_set_for)
    return computed


async def test_an_extractions_fact_written_alone_keeps_the_batchs_marks(item_read: Calls) -> None:
    """Fails when an extracted fact written alone for its label drops the marks the batch
    path reads: that its tags say in full where it applies, and that a model wrote its
    text, which a person's own call would otherwise store as verified by that person."""
    bulk = _input({"memory_key": "fact", "value": "one"})
    bulk._states_scope = bulk._extracted = True
    out, apart, _ = await bulk_labels.write_extracted(bulk, attributed=True)
    (body,) = item_read.alone
    assert (body._states_scope, body._extracted) == (True, True)
    assert body._audited_as == "memory.set_from_messages"
    assert apart == {"fact"} and [r.version for r in out.written] == [2]


async def test_every_fact_of_an_attributed_extraction_is_stored_apart(item_read: Calls) -> None:
    """Fails when a fact of an extraction that per-item reads attribute goes to the batch
    path, which stores it for every reader of the target, or `write_extracted` leaves a row
    it stores apart unnamed: every fact carries the request's items, so each is written
    alone, with the item set its label stores."""
    out, apart, _ = await bulk_labels.write_extracted(
        _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"}),
        attributed=True,
    )
    assert item_read.batched == [] and apart == {"one", "two"}
    assert [(b.memory_key, b._label.item_set_id) for b in item_read.alone] == [
        ("one", 7),
        ("two", 7),
    ]
    assert [(r.memory_key, r.version) for r in out.written] == [("one", 2), ("two", 2)]


async def test_an_extraction_its_items_refuse_writes_no_fact(item_read: Calls) -> None:
    """Fails when a fact whose items its label refuses (past `kept_label_max_items`) is
    written, or is answered as anything but that refusal: every fact carries the same
    items, so every one is refused and nothing is stored apart."""
    item_read.outcome = "refused"
    out, apart, _ = await bulk_labels.write_extracted(
        _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"}),
        attributed=True,
    )
    assert item_read.batched == [] and item_read.alone == [] and apart == frozenset()
    assert [(r.version, r.conflict_verdict) for r in out.written] == [
        (0, "per_item_label_over_limit")
    ] * 2


def _extraction_batch(calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    """The extraction's own reads and its batch path faked: no fact's value was deleted,
    and the batch writes each entry at version 1."""
    from server.memory.app import pipeline

    async def keep_all(_ch: Any, _scope: Any, entries: list[Any]) -> tuple[list[Any], list[Any]]:
        return entries, []

    async def batch(input: MemoryBulkSetInput) -> MemoryBulkSetOutput:
        calls.batched.append([e.memory_key for e in input.entries])
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in input.entries]
        )

    monkeypatch.setattr(pipeline, "drop_deleted_values", keep_all)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)


def _extraction_state(**kw: Any) -> Any:
    from server.memory.app import pipeline

    return pipeline.WorkflowState(
        org="acme",
        namespace="c",
        agent="a",
        user_id="u",
        session_id="s",
        messages=[],
        per_item_outcome="kept",
        **kw,
    )


@pytest.mark.parametrize("attributed", [False, True])
async def test_an_extraction_per_item_reads_attribute_is_settled_entry_by_entry(
    item_read: Calls, monkeypatch: pytest.MonkeyPatch, attributed: bool
) -> None:
    """Fails when an extraction that per-item reads attribute goes to the batch path, which
    would store every fact for every reader of the target, or when one they do not goes
    anywhere else: each fact of an attributed one is written alone, stored apart, with the
    request's outcome and the extraction's marks."""
    from server.memory.app import pipeline

    _extraction_batch(item_read, monkeypatch)
    state = _extraction_state(attributed=attributed)
    entries = [_BulkSetEntry(memory_key=k, value=k) for k in ("one", "two")]
    await pipeline._write_entries(state, entries)
    written = [w["memory_key"] for w in state.written]
    assert written == ["one", "two"] and state.refused == []
    if not attributed:
        assert item_read.batched == [["one", "two"]] and not item_read.alone
        assert state.apart == frozenset()
        return
    assert item_read.batched == [] and state.apart == {"one", "two"}
    for body in item_read.alone:
        assert (body.per_item_outcome, body._extracted, body._states_scope) == ("kept", True, True)


async def test_an_unattributed_extraction_writes_a_fact_over_a_shadow_version_alone(
    item_read: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a fact of an extraction no per-item read attributes goes to the batch path
    over a key whose version an earlier capture stored in the derived shadow: the batch
    would store a second live version in the target and leave that one live beside it.
    Written alone, the fact supersedes it; the other facts still go to the batch."""

    async def no_item_reads(ctx: Any, p: Any) -> ItemEvidence:
        return ItemEvidence()

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(labels, "_item_reads", no_item_reads)
    item_read.heads = {"one": [_head("c~derived", 3, ("r1#0",))]}
    out, apart, _ = await bulk_labels.write_extracted(
        _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"}),
        attributed=False,
    )
    assert item_read.batched == [["two"]] and [b.memory_key for b in item_read.alone] == ["one"]
    assert item_read.alone[0]._audited_as == "memory.set_from_messages"
    assert apart == {"one"} and [(r.memory_key, r.version) for r in out.written] == [
        ("one", 2),
        ("two", 1),
    ]


@pytest.mark.parametrize(("held", "auth"), [(True, True), (False, False)], ids=["held", "auth_off"])
async def test_an_unattributed_extraction_held_for_review_or_with_auth_off_reads_no_key(
    item_read: Calls, monkeypatch: pytest.MonkeyPatch, held: bool, auth: bool
) -> None:
    """Fails when an unattributed capture held for review, whose facts wait beside their
    keys' versions, or one with auth off, when no read is served the derived shadow, reads
    its keys or writes a fact alone: each goes to the batch path whole."""

    async def unread(*_: Any) -> Any:
        raise AssertionError("no key is read")

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth)
    monkeypatch.setattr(labels, "key_pairs", unread)
    bulk = _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"})
    bulk._propose = held
    out, apart, _ = await bulk_labels.write_extracted(bulk, attributed=False)
    assert item_read.batched == [["one", "two"]] and item_read.alone == []
    assert apart == frozenset() and [r.version for r in out.written] == [1, 1]


async def test_a_replayed_extraction_writes_a_fact_over_a_shadow_version_alone_unlabelled(
    computed: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a queued capture's replay, which binds no token and so is served no
    shadow version, sends a fact over a key that holds one to the batch path, which would
    leave that version live beside a second one, or labels the fact or stores it apart:
    written alone into the target with no label, its write supersedes that version, and
    the other facts still go to the batch."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    computed.heads = {"one": [_head("c~derived", 3, ("r1#0",), hidden=True)]}
    out, apart, _ = await bulk_labels.write_extracted(
        _input({"memory_key": "one", "value": "one"}, {"memory_key": "two", "value": "two"}),
        attributed=False,
    )
    assert computed.batched == [["two"]]
    ((body,),) = [computed.alone]
    assert (body.memory_key, body.namespace, body._label.entries) == ("one", "c", ())
    assert apart == frozenset() and [(r.memory_key, r.version) for r in out.written] == [
        ("one", 2),
        ("two", 1),
    ]
