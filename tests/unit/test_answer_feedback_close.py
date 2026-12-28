"""`assistant.feedback.close`: an admin of the answer's namespace who reads every namespace
the answer read settles a label that waits as an answer report. Any other caller, a
missing label and a run of another org answer as missing; an admin who cannot read the
note is refused 403 `note_unreadable` before the label's state is told, naming no
namespace, and one whose reach could not be verified is refused 503 with a retry. The home
namespace's history rules judge a close its admin check admitted there. A close copies the
label with its `ts` and the next version (the round trip on clickhouse-local, and a newer
label replacing it, is in test_answer_report_worklist.py), unless an erasure that deletes
the label reached it since the close began (a person erasure of a namespace that holds it
among them) or a full page of erasures is open; an unread erasure ledger or directory
fails the close. CH-free: the label read, the gates, the
erasure ledger, the directory and the insert are stubbed."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.assistant.api.models import AssistantFeedbackCloseInput
from server.assistant.api.ops import assistant_feedback_close
from server.assistant.app import feedback
from server.assistant.domain.feedback import EPOCH
from server.assistant.store import feedback as feedback_store
from server.auth import aliases, authz, machines
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
)
from server.erasure.app import ledger_reads
from server.operations.base import Role
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from server.transport.mcp_op import _INSTEAD, _NO_WORKAROUND, PERSON_DECISION, person_decision

ORG, HOME, READ, OTHER = "acme", "support", "policies", "billing"
MIRROR = "acl-0123456789abcdef01234567"  # a mirror's name (`naming.is_mirror_name`)
RUN = "assistant-" + "a" * 32
LABELER = "ada@example.com"
TS = datetime(2026, 3, 1, 12, 1, 0, 250000)
VERSION = 1_772_366_460_250_000_000
RETENTION = 90


def _label(**kw: Any) -> dict[str, Any]:
    """A stored label row as `label_of` reads it: every column."""
    return {
        "answered_at": datetime(2026, 3, 1, 12, 0),
        "ts": TS,
        "org": ORG,
        "namespace": HOME,
        "run_id": RUN,
        "kind": "label",
        "labeler": LABELER,
        "labeler_kind": "person",
        "label": "partly_correct",
        "criteria": {},
        "note": "The cutoff moved to the 15th.",
        "answer_sha256": "c" * 64,
        "fingerprint": "",
        "namespaces_read": [HOME, READ],
        "citations": [],
        "audience": "",
        "closed_at": EPOCH,
        "agent": "-",
        "user_id": LABELER,
        "session_id": "-",
        "actor": f"human:{LABELER}",
        "source_class": "asserted",
        "retention_days": 365,
        "version": VERSION,
        **kw,
    }


def _fence(namespaces: list[str]) -> str:
    """A person erasure's scope as a ledger read returns it (`ledger_sql.FENCE_SCOPE_VALUE`)."""
    fence = {"v": "speaker:fence", "namespaces": namespaces, "decisions_reach": "scope"}
    return json.dumps({**fence, "mirrors": {}})


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.label: dict[str, Any] | None = _label()
        self.admin = True
        self.reach: dict[str, bool | None] = {HOME: True, READ: True}
        self.reached: list[str] = []
        self.read: list[tuple[str, str, str, int]] = []
        self.inserted: list[dict[str, Any]] = []
        self.fleet = True
        # The namespaces and the users an unfinished erasure covers, the namespaces an
        # abandoned one covers, each read of the erasure ledger, each person whose
        # spellings were read, and the reads that raise (`ledger`, `directory`).
        self.erased: set[str] = set()
        self.erased_users: set[str] = set()
        # The namespaces of each unfinished person erasure.
        self.persons: list[list[str]] = []
        self.abandoned: set[str] = set()
        self.ledger: list[tuple[str, int]] = []
        self.spelled: list[str] = []
        self.down: set[str] = set()

        async def label_of(org: str, run_id: str, labeler: str, *, retention: int) -> Any:
            self.read.append((org, run_id, labeler, retention))
            return None if self.label is None or org != ORG else dict(self.label)

        async def row_in_scope(
            org: str, namespace: str, role: Role = Role.VIEWER, *, files_row: bool = False
        ) -> bool:
            assert (org, namespace, role, files_row) == (ORG, HOME, Role.ADMIN, True)
            return self.admin

        async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
            assert (org, role) == (ORG, Role.VIEWER)
            self.reached.append(namespace)
            return self.reach.get(namespace, False)

        async def unfinished_since(
            org: str,
            since_s: int,
            margin_s: int,
            *,
            limit: int | None = None,
            skip_abandoned: bool = False,
        ) -> list[dict[str, Any]]:
            self.ledger.append((org, since_s))
            if "ledger" in self.down:
                raise BackendUnavailableError("ledger down")
            erased = self.erased | (set() if skip_abandoned else self.abandoned)
            rows = [{"scope_type": "namespace", "scope_value": n} for n in sorted(erased)] + [
                {"scope_type": "user_id", "scope_value": u} for u in sorted(self.erased_users)
            ]
            rows += [{"scope_type": "speaker", "scope_value": _fence(ns)} for ns in self.persons]
            return rows[:limit]

        async def spellings(org: str, subject: str, **_: Any) -> list[str]:
            self.spelled.append(subject)
            if "directory" in self.down:
                raise BackendUnavailableError("directory down")
            return [subject]

        async def insert_rows(rows: list[dict[str, Any]]) -> None:
            self.inserted.extend(rows)

        async def fleet_at(ch: Any, migration: int) -> bool:
            assert migration == feedback_store.ANSWER_FEEDBACK_MIGRATION
            return self.fleet

        monkeypatch.setattr(feedback_store, "label_of", label_of)
        monkeypatch.setattr(feedback_store, "insert_rows", insert_rows)
        monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(ledger_reads, "unfinished_since", unfinished_since)
        monkeypatch.setattr(aliases, "spellings", spellings)
        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        monkeypatch.setattr(settings, "answer_feedback_retention_days", RETENTION)

    async def close(self, org: str = ORG) -> bool:
        out = await feedback.handle_assistant_feedback_close(
            AssistantFeedbackCloseInput(org=org, run_id=RUN, labeler=LABELER)
        )
        return out.closed


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def test_an_admin_who_reads_every_namespace_read_closes_the_report(world: World) -> None:
    assert await world.close() is True
    assert world.read == [(ORG, RUN, LABELER, RETENTION)]
    assert sorted(world.reached) == sorted([HOME, READ])
    # One read of the erasure ledger fences the copy; with no user erasure open, no
    # directory read.
    assert [org for org, _ in world.ledger] == [ORG] and world.spelled == []
    (row,) = world.inserted
    # The label as stored, with its ts, closed now at the next version.
    assert {k: v for k, v in row.items() if k not in ("closed_at", "version")} == {
        k: v for k, v in _label().items() if k not in ("closed_at", "version")
    }
    assert row["version"] == VERSION + 1 and row["closed_at"] > EPOCH


@pytest.mark.parametrize(
    "reach",
    [{READ: False}, {READ: None, OTHER: False}],
    ids=["not read", "not read beside an unverified one"],
)
@pytest.mark.parametrize(
    "label",
    [_label(), _label(label="correct"), _label(closed_at=TS)],
    ids=["open report", "no report", "closed"],
)
async def test_an_admin_who_cannot_read_the_note_is_refused_whatever_its_state(
    world: World, reach: dict[str, bool | None], label: dict[str, Any]
) -> None:
    world.label = {**label, "namespaces_read": [HOME, READ, OTHER]}
    world.reach |= {OTHER: True, **reach}
    with pytest.raises(AuthInsufficientError) as refused:
        await world.close()
    assert refused.value.extra.get("reason") == "note_unreadable"
    assert refused.value.status_code == 403
    assert not any(name in str(refused.value) for name in (HOME, READ, OTHER))
    assert world.ledger == [] and world.inserted == []


@pytest.mark.parametrize("unverified", [HOME, READ], ids=["home", "a namespace read"])
async def test_a_reach_that_could_not_be_verified_refuses_with_a_retry(
    world: World, unverified: str
) -> None:
    """Fails when an admin whose grants on a namespace the answer read could not be read is
    told to ask another admin (403 `note_unreadable`): only a retry tells whether they read
    the note."""
    world.reach[unverified] = None
    with pytest.raises(BackendUnavailableError) as refused:
        await world.close()
    assert refused.value.status_code == 503
    assert HOME not in str(refused.value) and READ not in str(refused.value)
    assert world.ledger == [] and world.inserted == []


@pytest.mark.parametrize("case", ["not admin", "missing", "other org"])
async def test_a_caller_without_admin_a_missing_label_and_another_org_answer_as_missing(
    world: World, case: str
) -> None:
    world.admin = case != "not admin"
    if case == "missing":
        world.label = None
    with pytest.raises(NotFoundError) as refused:
        await world.close(org="other" if case == "other org" else ORG)
    assert str(refused.value) == f"answer run {RUN!r} has no such label"
    assert world.reached == [] and world.inserted == []


@pytest.mark.parametrize("admin", [True, False], ids=["admin", "not admin"])
async def test_the_home_namespaces_rules_judge_a_close_its_admin_check_admitted(
    world: World, monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Fails when a close its admin check filed under the home namespace is not judged by
    that namespace's history rules before the copy is written, or when rules are asked
    for a caller the check refused."""
    world.admin = admin
    asked: list[tuple[str, int]] = []

    async def gate_row(op: str) -> None:
        asked.append((op, len(world.inserted)))

    monkeypatch.setattr(feedback, "gate_row", gate_row)
    if admin:
        assert await world.close() is True
    else:
        with pytest.raises(NotFoundError):
            await world.close()
    assert asked == ([("assistant.feedback.close", 0)] if admin else [])


@pytest.mark.parametrize(
    "label",
    [
        _label(closed_at=TS),
        _label(note=""),
        _label(label="correct"),
        _label(label="retracted", note=""),
        _label(labeler_kind="automation"),
    ],
    ids=["closed", "no note", "correct", "retracted", "automation"],
)
async def test_a_label_that_waits_as_no_report_is_not_closed(
    world: World, label: dict[str, Any]
) -> None:
    world.label = label
    assert await world.close() is False
    assert world.ledger == [] and world.inserted == []


async def test_a_fleet_below_the_tables_migration_refuses_before_the_label_is_read(
    world: World,
) -> None:
    world.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await world.close()
    assert refused.value.extra.get("reason") == "rollout_incomplete"
    assert world.read == [] and world.inserted == []


async def test_one_ledger_read_fences_every_namespace_the_answer_read(world: World) -> None:
    """Fails when a close reads the erasure ledger once for each namespace whose erasure
    deletes the label, which an answer that read many namespaces turns into as many round
    trips inside the op's budget."""
    many = [f"team-{i}" for i in range(20)]
    world.label = _label(namespaces_read=[HOME, *many])
    world.reach |= dict.fromkeys(many, True)
    world.erased = {many[-1]}
    with pytest.raises(ErasureRunningError):
        await world.close()
    assert len(world.ledger) == 1 and world.inserted == []


@pytest.mark.parametrize("erased", [HOME, READ], ids=["home", "a namespace read"])
async def test_an_erasure_that_deletes_the_label_refuses_its_copy(
    world: World, erased: str
) -> None:
    """The copy keeps the label's note and `ts`, which a census counts: written after an
    erasure deleted the label, it would bring both back."""
    world.erased = {erased}
    with pytest.raises(ErasureRunningError) as refused:
        await world.close()
    assert refused.value.status_code == 409
    assert world.inserted == []


@pytest.mark.parametrize(
    ("covered", "refused"),
    [(HOME, True), (READ, True), (OTHER, False)],
    ids=["home", "a namespace read", "another namespace"],
)
async def test_a_person_erasure_of_a_namespace_holding_the_label_refuses_its_copy(
    world: World, covered: str, refused: bool
) -> None:
    """Fails when the fence lets a person erasure through: its receipts step deletes the
    labels of an answer asked in or reading its namespaces that name its person by an
    address that is no Loom account, so a close that read the label before the step ran
    would write it back after. One of a namespace the answer was neither asked in nor read
    leaves the close alone, and no user erasure is open, so no directory is read."""
    world.persons = [[covered]]
    if refused:
        with pytest.raises(ErasureRunningError) as stopped:
            await world.close()
        assert stopped.value.status_code == 409
    else:
        assert await world.close() is True
    assert len(world.inserted) == int(not refused)
    assert len(world.ledger) == 1 and world.spelled == []


@pytest.mark.parametrize(
    ("read", "refused"),
    [(MIRROR, True), (OTHER, False)],
    ids=["a mirror", "an ordinary namespace"],
)
async def test_a_person_erasure_counts_for_any_mirror_the_answer_read(
    world: World, read: str, refused: bool
) -> None:
    """Fails when the fence reads a mirror's name as its scope's alone: the receipts step
    deletes in every mirror its namespaces have had, those removed or left out of the
    request too (`mirrors_of`), and a mirror's name does not say whose it is. The answer
    was asked outside the erasure's namespace and read one other namespace: a mirror
    refuses the close, an ordinary namespace does not."""
    world.label = _label(namespaces_read=[HOME, read])
    world.reach = {HOME: True, read: True}
    world.persons = [["ledgers"]]
    if refused:
        with pytest.raises(ErasureRunningError) as stopped:
            await world.close()
        assert stopped.value.status_code == 409
    else:
        assert await world.close() is True
    assert len(world.inserted) == int(not refused)
    assert len(world.ledger) == 1 and world.spelled == []


@pytest.mark.parametrize(
    ("user", "refused"),
    [(LABELER.upper(), True), ("bo@example.com", False)],
    ids=["the labeler", "another person"],
)
async def test_only_a_user_erasure_of_the_labeler_refuses_the_copy(
    world: World, user: str, refused: bool
) -> None:
    """A user erasure deletes the label only when it names the labeler, under any of their
    spellings: another person's leaves the close alone."""
    world.erased_users = {user}
    if refused:
        with pytest.raises(ErasureRunningError):
            await world.close()
    else:
        assert await world.close() is True
    assert len(world.inserted) == int(not refused)
    assert world.spelled == [LABELER]


async def test_an_abandoned_erasure_leaves_the_close_alone(world: World) -> None:
    """Fails when a saga the recovery worker gave up on refuses the close: it stays
    unfinished for good, so no label of an answer that read its namespace could be closed."""
    world.abandoned = {HOME, READ}
    assert await world.close() is True
    assert len(world.inserted) == 1


@pytest.mark.parametrize(("open_erasures", "refused"), [(99, False), (100, True)])
async def test_a_full_page_of_unfinished_erasures_refuses_the_close(
    world: World, open_erasures: int, refused: bool
) -> None:
    """Fails when a full page of unfinished erasures, the most one ledger read takes, lets
    the copy be written: one that deletes the label may lie past the page, so the page
    refuses whatever its rows reach. A page short of full is judged row by row, and other
    people's erasures leave the close alone."""
    world.erased_users = {f"user-{i}@example.com" for i in range(open_erasures)}
    if refused:
        with pytest.raises(ErasureRunningError):
            await world.close()
    else:
        assert await world.close() is True
    assert len(world.inserted) == int(not refused)


@pytest.mark.parametrize("down", ["ledger", "directory"])
async def test_an_unread_ledger_or_directory_fails_the_close_with_its_error(
    world: World, down: str
) -> None:
    """Fails when a read that could not tell whether an erasure runs writes the copy, or
    answers 409 `ERASURE_RUNNING` as if one did: the close fails with the read's own
    error and writes nothing. The directory is read for an open user erasure."""
    world.down = {down}
    world.erased_users = {"bo@example.com"}
    with pytest.raises(BackendUnavailableError, match=f"{down} down"):
        await world.close()
    assert world.inserted == []


def test_the_op_is_an_admins_row_scoped_write_kept_off_mcp() -> None:
    op = assistant_feedback_close
    assert op.required_role == Role.ADMIN and op.idempotent and op.row_scoped
    assert not op.audit and op.maturity == "experimental"
    assert op.name in _MCP_HIDDEN_OPS
    text = _INSTEAD[op.name]
    assert text == person_decision(
        "on the dashboard's Review queue → Reports → Answers → Close, which a namespace admin uses",
        "the CLI's `loom call` with this operation, the run id and the labeler",
    )
    assert text.startswith(f"{PERSON_DECISION}: ")
    assert text.endswith(f". Tell the user. {_NO_WORKAROUND}")
    assert ", or " in text and "assistant.feedback" not in text
