"""`memory.redact` of a version stored in its target's derived shadow. No token reaches a
shadow, so the caller is checked at ADMIN on the target, where the call files its ledger
row and its policy gate; one without that role is answered as for a missing version. A
version the caller's label scope of the target does not admit is scrubbed all the same and
answered as a missing one, whatever refuses or fails on the way. A lock on the key's head
under either of its names, or on a profile key built from it, refuses the scrub whatever
the caller reads, and the refusal names the lock's details only to a caller whose label
scope of the target serves the locked head."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz
from server.core import label_scope, request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain.policy_rules import PolicyDecision
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryRedactInput, MemoryRedactOutput
from server.memory.app import curation
from server.memory.store import history
from server.memory.store.history import HistoryTarget
from server.observability import degradations
from server.operations.base import Role

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET, OTHER_SET = 7, 8
MEMORY_ID = "11111111-1111-1111-1111-111111111111"
WHO = {"agent": "a", "user_id": "u1", "session_id": "-"}


@pytest.fixture
def bag() -> Iterator[request_work.RequestWork]:
    """A request's work bag, bound for the test alone."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        yield work


@pytest.fixture(autouse=True)
def _loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope as its loader builds it: of the target, the target's rows and
    its shadow's `READ_SET` rows; of any other name, that name's rows alone, a shadow's
    every row included."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (TARGET,):
            return LabelScope(targets=targets, shadows={SHADOW: (READ_SET,)})
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


def _version(namespace: str = SHADOW, label: int = READ_SET) -> dict[str, Any]:
    """Version 2 of key `plan`, as `find_history_target` reads it."""
    return {
        "org": ORG,
        "memory_id": MEMORY_ID,
        "namespace": namespace,
        **WHO,
        "memory_key": "plan",
        "version": 2,
        "content_sha256": "h1",
        "tags": [],
        "redacted_at": None,
        "expires_at": None,
        "source_trace": "",
        "memory_type": "semantic",
        "input_namespaces": ["r1#0"] if namespace == SHADOW else [],
        "label_set_id": label if namespace == SHADOW else 0,
        "reach_removed": [],
    }


class _OneVersion:
    """A ClickHouse client whose one row is the version a redact names."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any]:
        return self.row


class _Gated(Exception):
    """Raised by the policy gate, the step after the caller's check, to end the call."""


def _stop_at_the_gate(monkeypatch: pytest.MonkeyPatch, version: dict[str, Any]) -> list[Any]:
    """Serve `version` to the redact and end the call at its policy gate, keeping the
    namespace the call's check noted there."""
    gated: list[Any] = []

    async def gate(op: str) -> None:
        gated.append(request_work.row_namespace())
        raise _Gated

    monkeypatch.setattr(history, "_default_client", lambda: _OneVersion(version))
    monkeypatch.setattr(curation, "gate_row", gate)
    return gated


@pytest.mark.parametrize("namespace", [SHADOW, TARGET], ids=["shadow", "target"])
async def test_a_version_stored_in_the_shadow_is_redacted_as_its_targets(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """Fails when the caller is checked on the shadow, which the gate opens to no token,
    auth off too: every labelled version then answers `redacted=false`, so text that
    leaked into one can never be scrubbed. The call's row is filed under the target."""
    gated = _stop_at_the_gate(monkeypatch, _version(namespace))
    with pytest.raises(_Gated):
        await curation.handle_memory_redact(
            MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2)
        )
    assert gated == [(ORG, TARGET)]
    assert bag.row_namespace == (ORG, TARGET)


@pytest.mark.parametrize("verdict", [False, None], ids=["refused", "unverified"])
async def test_a_caller_without_admin_on_the_target_is_answered_as_for_a_missing_version(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, verdict: bool | None
) -> None:
    """The role is asked of the target at ADMIN; a refusal answers as a version that does
    not exist, never a 403 that would confirm it."""
    gated = _stop_at_the_gate(monkeypatch, _version())
    asked: list[tuple[str, Role]] = []

    async def reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append((namespace, role))
        return verdict

    monkeypatch.setattr(authz, "row_reach", reach)
    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2)
    )
    assert out == MemoryRedactOutput(redacted=False)
    assert asked == [(TARGET, Role.ADMIN)]
    assert gated == [] and bag.row_namespace is None


def _locked(namespace: str, label: int, **over: Any) -> memory_repo.MemoryRow:
    """The key's live head, locked `no_delete` by a person with a reason."""
    fields: dict[str, Any] = {
        "memory_id": MEMORY_ID,
        "org": ORG,
        "namespace": namespace,
        **WHO,
        "memory_key": "plan",
        "memory_type": "semantic",
        "value": "text",
        "confidence": 1.0,
        "version": 5,
        "pinned": False,
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "expires_at": None,
        "content_sha256": "h5",
        "input_namespaces": ["r1#0"] if namespace == SHADOW else [],
        "label_set_id": label if namespace == SHADOW else 0,
        "lock_mode": "no_delete",
        "lock_reason": "legal review of the plan",
        "locked_by": "dana",
        **over,
    }
    return memory_repo.MemoryRow(**fields)


def _refusal(exc: pytest.ExceptionInfo[HTTPException]) -> dict[str, Any]:
    assert exc.value.status_code == 423
    detail = exc.value.detail
    assert isinstance(detail, dict)
    return detail


@pytest.mark.parametrize(("label", "hidden"), [(READ_SET, False), (OTHER_SET, True)])
async def test_a_lock_on_a_labelled_head_names_its_details_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch, label: int, hidden: bool
) -> None:
    """Fails when the head is judged by the shadow's plain filter, which admits every row
    of the shadow: the refusal then names the reason and the person behind a lock on a
    head whose label the caller does not hold."""

    async def heads(*_: Any, **__: Any) -> list[memory_repo.MemoryRow]:
        return [_locked(SHADOW, label)]

    monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
    target = HistoryTarget.from_row(_version())
    with pytest.raises(HTTPException) as exc:
        await curation.redact_version(
            ORG, target, 2, memory_id=MEMORY_ID, reason="", redacted_by=""
        )
    detail = _refusal(exc)
    assert detail["lock_mode"] == "no_delete"
    shown = ("", "") if hidden else ("legal review of the plan", "dana")
    assert (detail["lock_reason"], detail["locked_by"]) == shown


@pytest.mark.parametrize(("label", "hidden"), [(READ_SET, False), (OTHER_SET, True)])
async def test_a_lock_on_a_labelled_profile_head_names_its_details_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch, label: int, hidden: bool
) -> None:
    """A profile key built from the memory, under the name the memory is stored under: its
    lock refuses the redact, and is named only to a reader of its head."""

    async def built_from(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"agent": "profiler", "session_id": "-", "memory_key": "profile", "newest": 4}]

    async def profile_head(identity: Any, key: str, **__: Any) -> memory_repo.MemoryRow:
        assert (identity.namespace, key) == (SHADOW, "profile")
        return _locked(SHADOW, label, memory_key="profile", agent="profiler")

    monkeypatch.setattr(memory_repo, "profile_keys_built_from", built_from)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", profile_head)
    target = HistoryTarget.from_row(_version())
    with pytest.raises(HTTPException) as exc:
        await curation._profiles_built_from(ORG, target, MEMORY_ID, gated=True)
    detail = _refusal(exc)
    assert detail["memory_key"] == "profile"
    shown = ("", "") if hidden else ("legal review of the plan", "dana")
    assert (detail["lock_reason"], detail["locked_by"]) == shown


@pytest.mark.parametrize(
    ("stored", "locked_in", "label", "hidden"),
    [(SHADOW, TARGET, 0, False), (TARGET, SHADOW, OTHER_SET, True)],
    ids=["shadow_version", "target_version"],
)
async def test_a_lock_on_the_keys_head_under_the_other_name_refuses_the_redaction(
    monkeypatch: pytest.MonkeyPatch, stored: str, locked_in: str, label: int, hidden: bool
) -> None:
    """Version 2 under one name was superseded by version 5 under the other, which a
    person locked `no_delete`. Fails when the redaction reads the key's head under the
    version's own name alone, which holds none: the scrub then deletes the evidence of a
    locked key. The heads are read in one statement, whatever the caller reads."""
    asked: list[tuple[str, str, dict[str, Any]]] = []

    async def heads(identity: Any, key: str, **kw: Any) -> list[memory_repo.MemoryRow]:
        asked.append((identity.namespace, key, kw))
        return [_locked(locked_in, label, version=5)]

    async def no_scrub(*_: Any, **__: Any) -> list[int]:
        raise AssertionError("nothing is scrubbed under a lock")

    monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
    monkeypatch.setattr(memory_repo, "redact_versions", no_scrub)
    target = HistoryTarget.from_row(_version(stored))
    with pytest.raises(HTTPException) as exc:
        await curation.redact_version(
            ORG, target, 2, memory_id=MEMORY_ID, reason="", redacted_by=""
        )
    assert asked == [(stored, "plan", {"scope": WHOLE_NAMESPACE, "strong": True})]
    detail = _refusal(exc)
    assert detail["lock_mode"] == "no_delete"
    shown = ("", "") if hidden else ("legal review of the plan", "dana")
    assert (detail["lock_reason"], detail["locked_by"]) == shown


def _redacting(monkeypatch: pytest.MonkeyPatch, label: int) -> None:
    """Serve version 2 of the shadow, labelled `label`, to a redact whose policy gate
    passes."""

    async def passes(op: str) -> None:
        return None

    monkeypatch.setattr(history, "_default_client", lambda: _OneVersion(_version(SHADOW, label)))
    monkeypatch.setattr(curation, "gate_row", passes)


@pytest.mark.parametrize(("label", "admitted"), [(READ_SET, True), (OTHER_SET, False)])
async def test_a_version_the_callers_labels_hide_is_scrubbed_and_answered_as_missing(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, label: int, admitted: bool
) -> None:
    """Fails when the answer of a scrub of a version the caller's scope of the target does
    not admit is the scrub's own: `redacted=true` and its counts tell the caller the
    version exists. The scrub runs either way, as memory.delete removes a version it does
    not serve."""
    _redacting(monkeypatch, label)
    scrubbed: list[tuple[str, str, int, str]] = []
    done = MemoryRedactOutput(
        redacted=True, redacted_at=datetime(2030, 1, 1), cache_rows_deleted=1, records_deleted=1
    )

    async def redact(org: str, target: HistoryTarget, version: int, **kw: Any) -> Any:
        scrubbed.append((org, target.namespace, version, kw["memory_id"]))
        return done

    monkeypatch.setattr(curation, "redact_version", redact)
    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2)
    )
    assert scrubbed == [(ORG, SHADOW, 2, MEMORY_ID)]
    assert out == (done if admitted else MemoryRedactOutput(redacted=False))


@pytest.mark.parametrize(("label", "admitted"), [(READ_SET, True), (OTHER_SET, False)])
@pytest.mark.parametrize("refusal", ["policy", "live_head", "lock", "failure"])
async def test_a_refusal_over_a_hidden_version_is_answered_as_for_a_missing_one(
    bag: request_work.RequestWork,
    monkeypatch: pytest.MonkeyPatch,
    label: int,
    admitted: bool,
    refusal: str,
) -> None:
    """A policy denies `memory.redact` on the target, the version is the key's live head,
    a lock on the key's head under the target refuses, or the head read fails. Fails when
    that reaches a caller whose scope does not admit the version: a 403, `refused_head`, a
    423 or a 503 tells it the version exists, which a missing id answers `redacted=false`.
    A caller the version is served hears each."""
    _redacting(monkeypatch, label)
    if refusal == "policy":

        async def denies(op: str) -> None:
            denied = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])
            raise PolicyForbiddenError("denied", denied)

        monkeypatch.setattr(curation, "gate_row", denies)

    async def heads(*_: Any, **__: Any) -> list[memory_repo.MemoryRow]:
        if refusal == "failure":
            raise BackendUnavailableError("the head read failed", operation="memory.redact")
        if refusal == "live_head":
            return [_locked(SHADOW, label, version=2, lock_mode="")]
        return [_locked(TARGET, 0)]

    monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
    call = curation.handle_memory_redact(MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2))
    if not admitted:
        assert await call == MemoryRedactOutput(redacted=False)
    elif refusal == "policy":
        with pytest.raises(PolicyForbiddenError):
            await call
    elif refusal == "live_head":
        assert await call == MemoryRedactOutput(redacted=False, refused_head=True)
    elif refusal == "lock":
        with pytest.raises(HTTPException) as exc:
            await call
        assert _refusal(exc)["lock_reason"] == "legal review of the plan"
    else:
        with pytest.raises(BackendUnavailableError):
            await call


@pytest.mark.parametrize(("label", "admitted"), [(READ_SET, True), (OTHER_SET, False)])
async def test_a_hidden_versions_scrub_adds_no_note_to_the_answer(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, label: int, admitted: bool
) -> None:
    """A step of the scrub notes a degradation, as an announcement that failed does. Fails
    when the note reaches a caller whose scope does not admit the version: the answer's
    `degradations` then tell it the version exists. A caller the version is served reads
    the note, and the redaction is told not to announce a hidden version."""
    _redacting(monkeypatch, label)
    announced: list[bool] = []

    async def redact(org: str, target: HistoryTarget, version: int, **kw: Any) -> Any:
        announced.append(kw["announce"])
        degradations.partial("memory.webhook", "not_announced", "down")
        return MemoryRedactOutput(redacted=True)

    monkeypatch.setattr(curation, "redact_version", redact)
    degradations.begin()
    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2)
    )
    assert out.redacted is admitted
    assert announced == [admitted]
    assert degradations.current() == (["memory.webhook: not_announced (down)"] if admitted else [])


async def test_drafts_are_judged_by_the_target_head_or_a_shadow_head_the_caller_reads() -> None:
    """Of the key's live heads under its two names (`KeyHeads`, stored and other), the one
    stored under the target spares the drafts, unless it is redacted; a head of the shadow
    spares them only when it holds the text, the target's head does not, and the caller's
    label scope admits it. Fails when a shadow head the caller reads leaves the drafts of
    the text it serves scrubbed, or when one the caller is not served spares them, which
    tells the caller a version it does not read holds the text."""
    shadow_version = HistoryTarget.from_row(_version())
    target_version = HistoryTarget.from_row(_version(TARGET))
    shadow_head = _locked(SHADOW, READ_SET, content_sha256="h1")
    hidden_head = _locked(SHADOW, OTHER_SET, content_sha256="h1")
    target_head = _locked(TARGET, 0, content_sha256="h1")
    other_text = _locked(TARGET, 0, content_sha256="h2")

    async def judged(version: HistoryTarget, stored: Any, other: Any) -> Any:
        heads = curation.KeyHeads(stored, other).by_name()
        return await curation._drafts_head(ORG, version, heads)

    assert await judged(shadow_version, shadow_head, target_head) is target_head
    assert await judged(shadow_version, None, target_head) is target_head
    assert await judged(shadow_version, shadow_head, None) is shadow_head
    assert await judged(shadow_version, hidden_head, None) is None
    assert await judged(shadow_version, shadow_head, other_text) is shadow_head
    assert await judged(shadow_version, hidden_head, other_text) is other_text
    assert await judged(target_version, target_head, shadow_head) is target_head
    assert await judged(target_version, None, shadow_head) is shadow_head
    assert await judged(target_version, None, hidden_head) is None
    scrubbed = _locked(TARGET, 0, content_sha256="h1", redacted_at=datetime(2030, 1, 1))
    assert await judged(shadow_version, None, scrubbed) is None
