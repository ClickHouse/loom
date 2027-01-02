"""`memory.copy_rule.run` previews what a copy rule would propose and writes nothing.

The rule comes from an in-memory store. The source and the destination are one fixture
table that the statements the server issues read on clickhouse-local, so a test that
names a row a rule never selects fails when the statement selects it. The tests that
need no memory read run without the binary, on a client that refuses every statement.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import audit_label, label_scope, naming
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.core.request_work import RequestWork, bind
from server.identity.app import restricted_access
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
from server.memory.app import copy_rules
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.domain.copy_outcome import deciding_copy, outcome_with
from server.memory.domain.copy_rules import MAX_CANDIDATES, MAX_PENDING, STOPPED_LISTED
from server.memory.store.rows import MemoryRow
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl
from tests.unit.principals import ORG, acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

TEAM, SOURCE = "team", "alice-notes"
WRITER = principal("writer", subject="sa:feeder", namespaces=(TEAM, SOURCE))
# A person who writes the destination and reads the source: a preview judges the
# destination as they are served it.
PERSON = principal("writer", subject="feeder", namespaces=(TEAM, SOURCE), service_account=False)
# A writer of the destination with no role on the source.
OUTSIDER = principal("writer", subject="sa:outsider", namespaces=(TEAM,))
NOW = datetime(2030, 1, 31, 12, 0, 0)
H1, H2 = "a" * 64, "b" * 64
CONDITIONS = '{"tags_all":["runbook"]}'
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tags, status, sensitivity, memory_id, content_sha256, cross_promoted_from_memory_id, "
    "cross_promoted_from_namespace, redacted_at, expires_at, tombstoned_at, created_at, "
    "updated_at"
)


def mid(key: str, agent: str = "writer") -> str:
    """The id of the fixture's source memory at `key` under `agent`."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{SOURCE}/{agent}/{key}"))


def _sql(value: Any) -> str:
    return "NULL" if value is None else f"'{value}'"


def _source(key: str, **over: Any) -> str:
    """A `VALUES` tuple: a live, active, namespace-wide source memory tagged `runbook`."""
    f: dict[str, Any] = {
        "namespace": SOURCE,
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "status": "active",
        "sensitivity": "",
        "tags": ["runbook"],
        "content_sha256": H1,
        "from_id": None,
        "from_namespace": "",
        "redacted_at": None,
        "expires_at": None,
        "tombstoned_at": None,
        **over,
    }
    f.setdefault("memory_id", mid(key, f["agent"]))
    return (
        f"('{ORG}', '{f['namespace']}', '{f['agent']}', '{f['user_id']}', "
        f"'{f['session_id']}', '{key}', '{f['memory_type']}', '\"text of {key}\"', 1, "
        f"{f['tags']!r}, '{f['status']}', '{f['sensitivity']}', '{f['memory_id']}', "
        f"'{f['content_sha256']}', {_sql(f['from_id'])}, '{f['from_namespace']}', "
        f"{_sql(f['redacted_at'])}, {_sql(f['expires_at'])}, {_sql(f['tombstoned_at'])}, "
        "'2029-06-01 00:00:00', '2029-06-01 00:00:00')"
    )


def _copy(key: str, **over: Any) -> str:
    """A `VALUES` tuple: the destination's copy of the source memory at `key`."""
    fields: dict[str, Any] = {
        "namespace": TEAM,
        "agent": "-",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}")),
        "from_id": mid(key),
        "from_namespace": SOURCE,
        **over,
    }
    return _source(key, **fields)


def _setup(*rows: str) -> tuple[str, ...]:
    return (ddl("memory"), f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(rows))


_PAST = NOW - timedelta(days=1)
# One source row for each thing a preview says, and what the destination holds for it.
_NAMESPACES = _setup(
    _source("a/new"),
    _source("b/copied"),
    _copy("b/copied"),
    _source("c/removed"),
    _copy("c/removed", tombstoned_at=_PAST),
    _source("d/edited", content_sha256=H2),
    _copy("d/edited"),
    _source("e/taken"),
    _source("e/taken", namespace=TEAM, agent="planner", memory_id=str(uuid.uuid4())),
    _source("f/high", sensitivity="high"),
    _source("g/proposed", status="proposed"),
    _source("h/of-a-user", user_id="u1"),
    _source("i/of-a-session", session_id="s1"),
    _source("j/twice", agent="planner"),
    _source("j/twice"),
    _source("k/a-copy", from_id=str(uuid.uuid4()), from_namespace="bob-notes"),
    _source("l/redacted", redacted_at=_PAST),
    _source("m/definition", memory_type="definition"),
    _source("n/expired", expires_at=_PAST),
)


class Unread:
    """A client no statement may reach."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        raise AssertionError("a memory was read: " + sql[:80])


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler over one stored rule, a gate that answers from the principal's own
    namespaces and roles, a fixed clock, and a record of what the call reads."""
    state = SimpleNamespace(
        rules={"runbooks": _rule()}, ch=Unread(), restricted=[], published=[], asked=[]
    )

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        row = state.rules.get(rule_id) if (org, namespace) == (ORG, TEAM) else None
        return dict(row) if row else None

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        state.asked.append((namespace, role))
        caller = copy_rules.current_auth()
        return caller is None or (namespace in caller.namespaces and max(caller.roles) >= role)

    async def note_restricted_access(auth: Any, **named: Any) -> bool:
        state.restricted.append((auth, named))
        return False

    @asynccontextmanager
    async def published_reads(org: str, namespaces: list[str]) -> Any:
        state.published.append((org, list(namespaces)))
        yield

    monkeypatch.setattr(copy_rules.repo, "find", find)
    # The handler's own checks, and those `named_namespaces` makes.
    for module in (copy_rules, authz):
        monkeypatch.setattr(module, "row_in_scope", row_in_scope)
    for module in (copy_rules, restricted_access):
        monkeypatch.setattr(module, "note_restricted_access", note_restricted_access)
    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", published_reads)
    monkeypatch.setattr(copy_rules, "get_client", lambda: state.ch)
    monkeypatch.setattr(copy_rules, "naive_utc_now", lambda: NOW)
    return state


def _rule(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": "runbooks",
        "revision": 3,
        "owner": "alice",
        "enabled": False,
        "from_namespace": SOURCE,
        "conditions": CONDITIONS,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
        "version": 7,
        "schedule_hours": 0,
        "schedule_revision": 0,
        "schedule_consented_at": None,
    }
    return {**fields, **over}


async def run(auth: Any = WRITER, rule_id: str = "runbooks", **over: Any) -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_run(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id=rule_id, **over)
        )


def _rows(out: Any) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Each listed row's status and reason, by key, agent and session."""
    return {(r.memory_key, r.agent, r.session_id): (r.status, r.reason) for r in out.rows}


# ---------------------------------------------------------------- over the fixture table


@needs_clickhouse
async def test_project_lessons_only_match_the_intended_team_and_rule(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copy_rules, "MAX_CANDIDATES", 1)
    rule_id = "project-" + "a" * 32
    preview.rules[rule_id] = _rule(rule_id=rule_id)
    prefix = f"lessons/{rule_id}/"
    intended = ["runbook", "project-team:team"]
    preview.ch = LocalCH(
        *_setup(
            _source(prefix + "ours", tags=intended),
            _source(prefix + "other-team", tags=["runbook", "project-team:other"]),
            _source(prefix + "ambiguous", tags=[*intended, "project-team:other"]),
            _source(prefix + "missing-team"),
            _source("lessons/project-" + "b" * 32 + "/other-rule", tags=intended),
            _source("lessons/without-rule", tags=intended),
        )
    )
    generic = await run()
    assert generic.matched == 0 and not generic.truncated
    out = await run(rule_id=rule_id)
    assert not out.truncated
    assert [(r.memory_key, r.status) for r in out.rows] == [(prefix + "ours", "would_apply")]


@needs_clickhouse
async def test_a_preview_names_every_selected_row_in_key_order(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    assert [(r.memory_key, r.agent, r.session_id, r.status, r.reason) for r in out.rows] == [
        ("a/new", "writer", "-", "would_apply", ""),
        ("c/removed", "writer", "-", "refused", "removed"),
        ("d/edited", "writer", "-", "noop", "diverged"),
        ("e/taken", "writer", "-", "refused", "collision"),
        ("f/high", "writer", "-", "refused", "sensitive"),
        ("g/proposed", "writer", "-", "refused", "pending_review"),
        ("i/of-a-session", "writer", "s1", "would_apply", ""),
        ("j/twice", "planner", "-", "would_apply", ""),
        ("j/twice", "writer", "-", "refused", "collision"),
        ("k/a-copy", "writer", "-", "refused", "is_a_copy"),
        ("l/redacted", "writer", "-", "refused", "redacted"),
        ("m/definition", "writer", "-", "refused", "type_not_copied"),
        ("n/expired", "writer", "-", "refused", "not_served"),
    ]
    assert out.model_dump(exclude={"rows"}) == {
        "rule_id": "runbooks",
        "revision": 3,
        "from_namespace": SOURCE,
        "conditions_sha256": copy_rules.hashlib.sha256(CONDITIONS.encode()).hexdigest(),
        # A preview is refused to a caller who cannot read the source, so it withholds
        # no count.
        "source_counts": "served",
        "matched": 14,
        "would_apply": 3,
        "noop": 1,
        "refused": 9,
        "already_copied": 1,
        "truncated": False,
        "reasons": {
            "removed": 1,
            "diverged": 1,
            "collision": 2,
            "sensitive": 1,
            "pending_review": 1,
            "is_a_copy": 1,
            "redacted": 1,
            "type_not_copied": 1,
            "not_served": 1,
        },
        "dry_run": True,
        "applied": 0,
        "failed": 0,
        "pending": 0,
        # A preview is no run: it records none and names no outcome.
        "outcome": None,
        "reason": None,
    }
    by_key = {(r.memory_key, r.agent): r for r in out.rows}
    # A row names its source memory, and the destination's copy where one is held.
    assert by_key["a/new", "writer"].memory_id == mid("a/new")
    assert by_key["a/new", "writer"].content_sha256 == H1
    assert by_key["a/new", "writer"].target_memory_id == ""
    for key in ("c/removed", "d/edited"):
        held = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}"))
        assert by_key[key, "writer"].target_memory_id == held
    # The source was read as a viewer, on a paused rule, inside the published reads of
    # the source, the destination and the destination's shadow, where a labelled copy is.
    assert preview.asked == [(SOURCE, Role.VIEWER)]
    assert preview.published == [(ORG, [SOURCE, TEAM, naming.shadow_of(TEAM)])]
    assert [(auth, named) for auth, named in preview.restricted] == [
        (WRITER, {"op": "memory.copy_rule.run", "org": ORG, "namespace": SOURCE, "transport": "op"})
    ]


@needs_clickhouse
async def test_a_row_filed_under_a_user_is_never_a_candidate(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    assert "h/of-a-user" not in {r.memory_key for r in out.rows}
    # It is in no count either: 15 source rows carry the tag, and 14 matched.
    assert out.matched == 14 == out.would_apply + out.noop + out.refused + out.already_copied


@needs_clickhouse
async def test_a_row_filed_under_a_session_is_a_candidate(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    assert _rows(await run())["i/of-a-session", "writer", "s1"] == ("would_apply", "")


@needs_clickhouse
async def test_a_high_row_shows_no_hash(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    hashes = {r.memory_key: r.content_sha256 for r in out.rows}
    assert hashes["f/high"] == ""
    # Every other listed row carries its hash, so a blank one is the grade's doing.
    assert {h for key, h in hashes.items() if key != "f/high"} == {H1, H2}


@needs_clickhouse
@pytest.mark.parametrize(
    ("conditions", "listed"),
    [
        ('{"tags_any":["decision:owner:ka"]}', {"o/plain": ""}),
        ('{"tags_all":["owned"]}', {"o/plain": "", "p/high": "sensitive"}),
    ],
)
async def test_a_rule_that_names_a_people_tag_lists_no_high_row(
    preview: Any, conditions: str, listed: dict[str, str]
) -> None:
    """A people tag names a decision's owner or decision maker, and a rule copies no
    `high` value. Fails when a preview of a rule whose conditions name one lists a `high`
    row, as refused too, or when a rule that names no person leaves it out. An evaluation
    whose conditions name a person reports no store figures: fails when it answers the
    statements counted or the bytes read, or when another rule's evaluation withholds
    them."""
    owned = ["owned", "decision:owner:ka"]
    preview.ch = LocalCH(
        *_setup(_source("o/plain", tags=owned), _source("p/high", tags=owned, sensitivity="high"))
    )
    preview.rules["runbooks"] = _rule(conditions=conditions)
    bag = RequestWork()
    with bind(bag):
        out = await run()
    assert {r.memory_key: r.reason for r in out.rows} == listed
    assert bag.store_parts_withheld is ("p/high" not in listed)


@needs_clickhouse
async def test_two_sources_of_one_key_the_first_keeps_it(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    rows = _rows(await run())
    assert rows["j/twice", "planner", "-"] == ("would_apply", "")
    assert rows["j/twice", "writer", "-"] == ("refused", "collision")


@needs_clickhouse
async def test_the_answer_holds_at_most_limit_rows_and_counts_all(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run(limit=2)
    assert [r.memory_key for r in out.rows] == ["a/new", "c/removed"]
    assert (out.matched, out.would_apply, out.noop, out.refused, out.already_copied) == (
        14,
        3,
        1,
        9,
        1,
    )
    assert sum(out.reasons.values()) == out.noop + out.refused


def _labelled(key: str, namespace: str, columns: str, values: str) -> str:
    """An INSERT of the source memory at `key` stored in `namespace` with the label
    `columns` set to `values`."""
    row = _source(key, namespace=namespace)
    return f"INSERT INTO loom.memory ({_COLUMNS}, {columns}) VALUES {row[:-1]}, {values})"


@needs_clickhouse
async def test_the_candidates_are_read_in_the_callers_label_scope(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of the source that carries another namespace's removal the caller holds is a
    candidate as any other: its copy carries the removal. One whose removal lapsed for the
    caller is no candidate, as for a missing row. No row of the source's derived shadow is
    one, served to the caller or not, since a rule never copies it, and neither is one of
    the destination's shadow. Fails when the read leaves out the label condition or reads
    a shadow."""
    shadow = naming.shadow_of(SOURCE)
    preview.ch = LocalCH(
        *_setup(_source("a/new")),
        _labelled("b/served", shadow, "label_set_id, input_namespaces", "7, ['r1#0']"),
        _labelled("c/removal", SOURCE, "reach_removed", "['finance#0:default_label']"),
        _labelled("d/unserved", shadow, "label_set_id, input_namespaces", "8, ['r2#0']"),
        _labelled("e/team", naming.shadow_of(TEAM), "label_set_id", "7"),
        _labelled("f/lapsed", SOURCE, "reach_removed", "['r9#0:default_label']"),
    )
    monkeypatch.setattr(label_scope, "_loader", _serves_set_7)
    assert _rows(await run()) == {
        ("a/new", "writer", "-"): ("would_apply", ""),
        ("c/removal", "writer", "-"): ("would_apply", ""),
    }


async def _serves_set_7(org: str, targets: Any) -> label_scope.LabelScope:
    """A caller served label set 7 of the source's shadow, for whom the source's removal of
    `r9` lapsed."""
    return label_scope.LabelScope(
        targets=targets,
        unheld={SOURCE: ("r9#0:default_label",)},
        shadows={naming.shadow_of(SOURCE): (7,)},
    )


@needs_clickhouse
async def test_the_audit_rows_counts_reach_only_a_reader_of_the_source_that_reads_all_of_it(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row counts the candidates its caller reads, and another reader of the
    source may not read each of them: one whose removal lapsed for that reader. The row
    carries no label of a candidate, so every viewer of the destination is served it, and
    its counts are answered only to a reader of the source whose label scope of it leaves
    no memory out, whatever this run counted: `r9`'s lapsed removal, which no candidate
    here carries, withholds them too. Fails when a candidate's label withholds the row, or
    when the counts reach a reader of the source a removal leaves memories out of."""
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op
    from server.memory.app.copy_rule_audit import counted_sources
    from server.memory.domain.copy_rules import RUN_EVENT

    removal = "finance#0:default_label"
    preview.ch = LocalCH(
        *_setup(_source("a/new")),
        _labelled("c/removal", SOURCE, "reach_removed", f"['{removal}']"),
    )
    monkeypatch.setattr(label_scope, "_loader", _serves_set_7)
    out = await run()
    assert op.audit_subject is not None
    subject = op.audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"),
        out.model_dump(mode="json"),
    )
    assert (subject["matched"], audit_label.FIELD in subject) == (2, False)
    rows = [(RUN_EVENT, json.dumps(subject))]
    readers = frozenset({SOURCE})

    async def reads_all(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)

    async def finance_lapsed(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={SOURCE: (removal,)})

    for loader, counted in (
        (_serves_set_7, frozenset()),
        (reads_all, readers),
        (finance_lapsed, frozenset()),
    ):
        monkeypatch.setattr(label_scope, "_loader", loader)
        assert await audit_label.served(ORG, [rows[0][1]]) == [True]
        assert await counted_sources(ORG, rows, readers, op="audit.list") == counted, loader


def _labelled_copy(key: str, label_set_id: int, **over: Any) -> str:
    """An INSERT of the destination's copy of the source memory at `key`, stored in the
    destination's shadow under label set `label_set_id`."""
    row = _copy(key, namespace=naming.shadow_of(TEAM), **over)
    return f"INSERT INTO loom.memory ({_COLUMNS}, label_set_id) VALUES {row[:-1]}, {label_set_id})"


async def _serves_team_set_7(org: str, targets: Any) -> label_scope.LabelScope:
    """A caller served label set 7 of the destination's shadow and not set 8."""
    shadows = {naming.shadow_of(TEAM): (7,)} if TEAM in (targets or ()) else {}
    return label_scope.LabelScope(targets=targets, shadows=shadows)


@needs_clickhouse
@pytest.mark.parametrize("person", [True, False], ids=["person", "service_account"])
async def test_a_hidden_copy_is_none_to_a_persons_preview_and_a_collision_to_a_service_account(
    preview: Any, monkeypatch: pytest.MonkeyPatch, person: bool
) -> None:
    """The destination's shadow holds copies of label set 8, which the caller does not
    read, and one of set 7, which it reads. A copy of set 8 is no copy for a person's
    preview: each of its candidates is `would_apply` with no id, as beside no copy. A
    service account's preview judges every copy, as its run does: an outcome a hidden copy
    decided is a collision with no id, and a write over a hidden copy names no id. Either
    way no reason or count says what the hidden copy is, and the copy of set 7 decides its
    candidate. The audit row keeps that answer and carries the label of set 7 alone. Fails
    when the answer or the audit row names a hidden copy's id or state, in a row, a reason,
    a count or a label, or when a person is judged by a copy they do not read."""
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    hidden = {
        "a/pending": {"status": "proposed"},
        "b/rejected": {"status": "rejected"},
        "c/removed": {"tombstoned_at": _PAST},
        "d/copied": {},
        "e/diverged": {},
        "g/edited-over-removed": {"tombstoned_at": _PAST},
    }
    edited = ("e/diverged", "g/edited-over-removed")
    preview.ch = LocalCH(
        *_setup(
            *(_source(key, content_sha256=H2 if key in edited else H1) for key in hidden),
            _source("f/served-pending"),
        ),
        *(_labelled_copy(key, 8, **over) for key, over in hidden.items()),
        _labelled_copy("f/served-pending", 7, status="proposed"),
    )
    monkeypatch.setattr(label_scope, "_loader", _serves_team_set_7)
    out = await run(PERSON if person else WRITER)
    new, collision = ("would_apply", "", ""), ("refused", "collision", "")
    # A service account is answered what every copy decided, a hidden one's outcome as a
    # collision; over the removed copy of an earlier text its run writes, naming no id.
    writes = "g/edited-over-removed"
    told = {key: new if person or key == writes else collision for key in hidden}
    counts, reasons = (7, 6, 1, 0, 0), {"pending": 1}
    if not person:
        counts, reasons = (7, 1, 1, 5, 0), {"collision": 5, "pending": 1}
    assert {r.memory_key: (r.status, r.reason, r.target_memory_id) for r in out.rows} == {
        **told,
        "f/served-pending": (
            "noop",
            "pending",
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/f/served-pending")),
        ),
    }
    answered = (out.matched, out.would_apply, out.noop, out.refused, out.already_copied)
    assert (answered, out.reasons) == (counts, reasons)
    text = out.model_dump_json()
    for key in hidden:
        assert str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}")) not in text
    # The audit row keeps the answer, with the label of the copy it counts that the caller
    # reads, so `audit.list` serves it to the caller and to that copy's other readers.
    subject = op.audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"),
        out.model_dump(mode="json"),
    )
    kept = ("matched", "would_apply", "noop", "refused", "already_copied", "reasons")
    assert tuple(subject[name] for name in kept) == (*counts, reasons)
    shadow = {"namespace": naming.shadow_of(TEAM), "input_namespaces": [], "reach_removed": []}
    assert subject[audit_label.FIELD] == [{**shadow, "label_set_id": 7}]


@needs_clickhouse
async def test_the_copy_that_answers_decides_what_the_caller_is_told(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a run wrote again under the other name keeps its id and leaves a tombstone
    behind it. Of the two, a row the caller, a person, does not read is no copy for their
    preview: a served copy over a hidden tombstone answers for the candidate and is named,
    and beside a hidden copy the served tombstone answers, `removed` while the source is
    unchanged. Fails when the caller is judged by the id, which both rows carry, or a
    hidden copy answers."""
    served, hidden = "p/served-over-hidden-tombstone", "q/hidden-over-served-tombstone"
    preview.ch = LocalCH(
        *_setup(
            _source(served),
            _copy(served, status="proposed"),
            _source(hidden),
            _copy(hidden, tombstoned_at=_PAST),
        ),
        _labelled_copy(served, 8, tombstoned_at=_PAST),
        _labelled_copy(hidden, 8, status="proposed"),
    )
    monkeypatch.setattr(label_scope, "_loader", _serves_team_set_7)
    out = await run(PERSON)
    assert {r.memory_key: (r.status, r.reason, r.target_memory_id) for r in out.rows} == {
        served: ("noop", "pending", str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{served}"))),
        hidden: ("refused", "removed", str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{hidden}"))),
    }


@needs_clickhouse
async def test_a_copy_the_caller_reads_on_its_own_rows_is_named(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller reads label set 9 of the destination's shadow on the rows it wrote
    alone, and wrote this rule's undecided copy there: the answer names the copy and
    counts it in `pending`, as `memory.get` serves it. Fails when the condition of the
    rows served is rendered without the table that names a row's writer."""
    key = "r/own-copy"
    copy = _copy(key, namespace=naming.shadow_of(TEAM), status="proposed")
    preview.ch = LocalCH(
        *_setup(_source(key)),
        f"INSERT INTO loom.memory ({_COLUMNS}, label_set_id, actor, source_trace) VALUES "
        f"{copy[:-1]}, 9, 'agent:feeder', 'copy_rule:runbooks@3')",
    )

    async def own_rows(org: str, targets: Any) -> label_scope.LabelScope:
        if TEAM not in (targets or ()):
            return label_scope.LabelScope(targets=targets)
        return label_scope.LabelScope(
            targets=targets,
            own_only={naming.shadow_of(TEAM): frozenset({9})},
            own_actor="agent:feeder",
        )

    monkeypatch.setattr(label_scope, "_loader", own_rows)
    out = await run()
    named = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}"))
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        (key, "noop", "pending", named)
    ]
    assert out.pending == 1


def _others(key: str, *deleted: bool) -> list[str]:
    """The destination's rows at `key` under three identities that are not a copy's,
    each deleted where `deleted` says so. The first two sort before a copy's identity in
    the table's order and the live one of a mixed key sorts last, so a read that kept
    a key's first two rows in that order would cut the copy or the live row."""
    identities: tuple[dict[str, str], ...] = (
        {"agent": "!bot"},
        {"agent": "#bot", "user_id": "u1"},
        {"session_id": "s1"},
    )
    return [
        _source(
            key,
            namespace=TEAM,
            memory_id=str(uuid.uuid4()),
            tombstoned_at=_PAST if gone else None,
            **identity,
        )
        for identity, gone in zip(identities, deleted, strict=True)
    ]


@needs_clickhouse
async def test_the_destination_read_answers_two_rows_a_key_and_the_same_outcome() -> None:
    """A key held under many identities answers two rows: the row at the copy's identity
    first, then rows of other identities, live ones before deleted ones. Each outcome is
    the one every row of the key gives."""
    setup = _setup(
        _copy("p/copied"),
        *_others("p/copied", False, False, False),
        _copy("q/removed", tombstoned_at=_PAST),
        *_others("q/removed", True, True, False),
        *_others("r/taken", True, True, False),
        *_others("s/free", True, True, True),
    )
    keys = ["p/copied", "q/removed", "r/taken", "s/free"]
    # With the rows' names and whether a scope admits them, as the evaluation reads them.
    held = await copy_rules.memory_repo.rows_at_keys(
        ORG,
        TEAM,
        keys,
        label=label_scope.every_row(TEAM),
        served=label_scope.every_row(TEAM),
        ch=LocalCH(*setup),
    )
    at_key: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
    for row in held:
        at_key[row["memory_key"]].append(row)
    assert {key: len(rows) for key, rows in at_key.items()} == dict.fromkeys(keys, 2)

    def outcome(key: str, sha256: str = H1) -> tuple[str, str]:
        source = SimpleNamespace(memory_id=mid(key), namespace=SOURCE, content_sha256=sha256)
        judged = outcome_with(source, at_key[key], deciding_copy(source, at_key[key]))
        return judged.status, judged.reason

    # The copy is one of the two rows, whatever else holds the key.
    assert outcome("p/copied") == ("already_copied", "")
    assert outcome("p/copied", H2) == ("noop", "diverged")
    # An edited source over its removed copy would be written, so the one live row of
    # another identity is the other row read, and refuses it.
    assert outcome("q/removed") == ("refused", "removed")
    assert outcome("q/removed", H2) == ("refused", "collision")
    assert outcome("r/taken") == ("refused", "collision")
    assert outcome("s/free") == ("would_apply", "")


@needs_clickhouse
async def test_the_destination_read_tells_a_redacted_copy_from_an_edited_source() -> None:
    """The read of the destination answers whether each row is redacted, so the evaluation
    holds a rejected, undecided or removed copy whose hash is a marker's, as the write
    does. Fails when the read leaves `redacted_at` out and such a copy is judged as one
    of a text the source no longer holds."""
    setup = _setup(
        _copy("p/rejected", status="rejected", content_sha256=H2, redacted_at=_PAST),
        _copy("q/undecided", status="proposed", content_sha256=H2, redacted_at=_PAST),
        _copy("r/removed", tombstoned_at=_PAST, content_sha256=H2, redacted_at=_PAST),
        _copy("s/edited", status="rejected", content_sha256=H2),
    )
    keys = ["p/rejected", "q/undecided", "r/removed", "s/edited"]
    # With the rows' names, as the evaluation reads them.
    every = label_scope.every_row(TEAM)
    held = await copy_rules.memory_repo.rows_at_keys(
        ORG, TEAM, keys, label=every, served=every, ch=LocalCH(*setup)
    )
    at_key = {row["memory_key"]: [row] for row in held}
    assert sorted(at_key) == keys

    def outcome(key: str) -> tuple[str, str]:
        source = SimpleNamespace(memory_id=mid(key), namespace=SOURCE, content_sha256=H1)
        judged = outcome_with(source, at_key[key], deciding_copy(source, at_key[key]))
        return judged.status, judged.reason

    assert outcome("p/rejected") == ("refused", "rejected")
    assert outcome("q/undecided") == ("noop", "pending")
    assert outcome("r/removed") == ("refused", "removed")
    assert outcome("s/edited") == ("would_apply", "")


# A removal entry of the destination the caller does not hold.
_UNHELD = "r9#0:default_label"


async def _hides_set_8_and_r9(org: str, targets: Any) -> label_scope.LabelScope:
    """A caller served label set 7 of the destination's shadow, not set 8, and for whom
    the destination's removal of `r9` lapsed."""
    if TEAM not in (targets or ()):
        return label_scope.LabelScope(targets=targets)
    return label_scope.LabelScope(
        targets=targets, shadows={naming.shadow_of(TEAM): (7,)}, unheld={TEAM: (_UNHELD,)}
    )


def _another(key: str, namespace: str = TEAM, label: str = "", **over: Any) -> str:
    """An INSERT of a live row of the destination at `key` that is no copy of a source,
    with the label columns `label` sets (`label_set_id = 8`, say) when it names any."""
    row = _source(key, namespace=namespace, memory_id=str(uuid.uuid4()), **over)
    if not label:
        return f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {row}"
    columns, values = label.split(" = ")
    return f"INSERT INTO loom.memory ({_COLUMNS}, {columns}) VALUES {row[:-1]}, {values})"


@needs_clickhouse
async def test_a_row_the_caller_does_not_read_holds_the_key_against_nothing(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person is served none of these live rows, none of them the source's copy:
    another identity's row of label set 8 in the destination's shadow, a memory at the
    copy's identity there of set 8, and one under the destination's own name that carries
    a removal the person does not hold. Another identity's row of set 7 and one under the
    destination's own name, which the person reads, hold their keys. The person's preview
    answers and audits as with none of the hidden rows there. Fails when a row the caller
    does not read refuses a candidate as a collision."""
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    shadow = naming.shadow_of(TEAM)
    keys = ("a/other-identity", "b/here-in-the-shadow", "c/here-removed", "d/read", "e/read-set")
    read = (
        _another("d/read", agent="planner"),
        _another("e/read-set", shadow, "label_set_id = 7", agent="planner"),
    )
    hidden = (
        _another(keys[0], shadow, "label_set_id = 8", agent="planner"),
        _another(keys[1], shadow, "label_set_id = 8", agent="-"),
        _another(keys[2], label=f"reach_removed = ['{_UNHELD}']", agent="-"),
    )
    monkeypatch.setattr(label_scope, "_loader", _hides_set_8_and_r9)

    async def call(*held: str) -> tuple[Any, ...]:
        preview.ch = LocalCH(*_setup(*(_source(key) for key in keys)), *read, *held)
        out = await run(PERSON)
        subject = op.audit_subject(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"),
            out.model_dump(mode="json"),
        )
        return out.model_dump(), subject

    beside = await call(*hidden)
    assert beside == await call()
    assert {r["memory_key"]: (r["status"], r["reason"]) for r in beside[0]["rows"]} == {
        **dict.fromkeys(keys[:3], ("would_apply", "")),
        **dict.fromkeys(keys[3:], ("refused", "collision")),
    }


@needs_clickhouse
async def test_the_row_of_another_identity_read_is_a_live_one_the_caller_is_served() -> None:
    """The key holds the copy's identity under both names, so the read answers one row of
    another identity: a live one the caller is served before a live one it is not, which
    sort first in the table. Fails when a row the caller is not served crowds out a live
    one it reads, so a judgement less the rows the caller is not served finds the key
    free."""
    key, shadow = "t/crowded", naming.shadow_of(TEAM)
    hidden = [
        _another(key, label=f"reach_removed = ['{_UNHELD}']", agent=agent)
        for agent in ("!bot", "#bot", "+bot")
    ]
    setup = (
        *_setup(_copy(key, status="rejected")),
        _labelled_copy(key, 7, tombstoned_at=_PAST),
        *hidden,
        _another(key, agent="planner"),
    )
    held = await copy_rules.memory_repo.rows_at_keys(
        ORG,
        TEAM,
        [key],
        label=label_scope.every_row(TEAM, shadow),
        served=await _hides_set_8_and_r9(ORG, (TEAM,)),
        ch=LocalCH(*setup),
    )
    assert [(r["agent"], r["served"]) for r in held if r["agent"] != "-"] == [("planner", True)]


def _bulk(count: int) -> tuple[str, ...]:
    """`count` source memories tagged `runbook`, keyed `bulk/0000` upward."""
    return (
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, tags, content_sha256) "
        f"SELECT '{ORG}', '{SOURCE}', 'writer', '-', '-', "
        "concat('bulk/', leftPad(toString(number), 4, '0')), 'semantic', '\"x\"', 1, "
        f"['runbook'], '{H1}' FROM numbers({count})",
    )


@needs_clickhouse
async def test_more_than_1000_matches_answer_truncated(preview: Any) -> None:
    preview.ch = LocalCH(*_bulk(MAX_CANDIDATES + 1))
    out = await run(limit=1000)
    # A run would propose the rule's bound of them and defer the rest.
    assert (out.truncated, out.matched, out.would_apply) == (True, 1000, MAX_PENDING)
    assert out.reasons == {"deferred": 1000 - MAX_PENDING}
    # The first 1000 by key were evaluated: the 1001st is in no row and no count.
    assert [out.rows[0].memory_key, out.rows[-1].memory_key] == ["bulk/0000", "bulk/0999"]
    preview.ch = LocalCH(*_bulk(MAX_CANDIDATES))
    whole = await run()
    assert (whole.truncated, whole.matched, len(whole.rows)) == (False, 1000, 100)


@needs_clickhouse
async def test_the_candidates_read_takes_the_source_alone_under_a_plain_limit(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1,000 of the source's own memories and two rows of its derived shadow the caller
    is served, sorted before and after them: the statement reads the source namespace
    alone and stops at the bound with a plain `LIMIT`, which lets ClickHouse sort only the
    rows it keeps, so the evaluation is whole and names no shadow row. Fails when the read
    takes the shadow too, or bounds each namespace apart (`LIMIT BY`), which sorts every
    match."""
    shadow = naming.shadow_of(SOURCE)
    label = ("label_set_id, input_namespaces", "7, ['r1#0']")
    preview.ch = RecordedCH(
        *_bulk(MAX_CANDIDATES),
        _labelled("a/served", shadow, *label),
        _labelled("z/served", shadow, *label),
    )
    monkeypatch.setattr(label_scope, "_loader", _serves_set_7)
    out = await run(limit=1000)
    assert (out.truncated, out.matched, out.refused) == (False, MAX_CANDIDATES, 0)
    assert [out.rows[0].memory_key, out.rows[-1].memory_key] == ["bulk/0000", "bulk/0999"]
    [(sql, params, answer)] = [a for a in preview.ch.answers if "{lim:UInt32}" in a[0]]
    # The label condition names the source alone, and binds no shadow.
    assert "namespace = {ls_t0:String}" in sql and params["ls_t0"] == SOURCE
    assert shadow not in repr(params)
    assert sql.rstrip().endswith("LIMIT {lim:UInt32}") and " BY namespace" not in sql
    assert {row["namespace"] for row in answer} == {SOURCE}


# ---------------------------------------------------------------- refusals: nothing is read


async def test_a_rule_this_build_cannot_parse_previews_nothing(preview: Any) -> None:
    """A condition a later build added, text that is no JSON object, and conditions that
    select nothing by themselves each answer 422 before the source is asked for."""
    for stored in ('{"tags_all":["runbook"],"min_age_hours":2}', "not json", '{"agent":"a"}'):
        preview.rules["runbooks"] = _rule(conditions=stored)
        with pytest.raises(ValidationError, match="cannot evaluate the conditions"):
            await run()
    assert (preview.asked, preview.published, preview.restricted) == ([], [], [])


async def test_a_deleted_rule_is_not_found(preview: Any) -> None:
    preview.rules["runbooks"] = _rule(tombstoned_at=NOW)
    for rule_id in ("runbooks", "absent"):
        with pytest.raises(NotFoundError, match=f"no copy rule '{rule_id}' in this namespace"):
            await run(rule_id=rule_id)
    assert (preview.asked, preview.published) == ([], [])


async def test_a_caller_who_cannot_read_the_source_is_refused_before_any_read(
    preview: Any,
) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        await run(OUTSIDER)
    # The source is named only to a reader of it.
    assert str(refused.value) == "the caller cannot read the source of copy rule 'runbooks'"
    assert preview.asked == [(SOURCE, Role.VIEWER)]
    assert (preview.published, preview.restricted) == ([], [])


async def test_a_projection_that_is_behind_fails_the_call(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def behind(org: str, namespaces: list[str]) -> Any:
        raise ProjectionBehindError("the projection is behind")
        yield

    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", behind)
    with pytest.raises(ProjectionBehindError):
        await run()


# ---------------------------------------------------------------- over stubbed reads


def _memory(key: str, version: int = 1, **over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": mid(key),
        "org": ORG,
        "namespace": SOURCE,
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": "text",
        "confidence": 1.0,
        "version": version,
        "pinned": False,
        "created_at": NOW,
        "updated_at": NOW,
        "expires_at": None,
        "tags": ["runbook"],
        "content_sha256": H1,
    }
    return MemoryRow(**{**fields, **over})


@pytest.fixture
def stubbed(preview: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler over reads that answer `preview.read`, `preview.held` and
    `preview.copies`."""
    preview.read, preview.held, preview.calls = [], [], []
    preview.copies = {
        "pending": 0,
        "shared": 0,
        "shared_ids": frozenset(),
        "labelled": {},
        "stopped": 0,
        "stopped_rows": [],
        "stopped_labels": [],
    }

    async def candidates(org: str, source: str, conditions: Any, **named: Any) -> list[Any]:
        preview.calls.append(("candidates", org, source, named["limit"], named["scope"].scope))
        return list(preview.read)

    async def rows_at_keys(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        preview.calls.append(("rows_at_keys", org, namespace, list(keys)))
        return list(preview.held)

    async def copies(
        org: str, namespace: str, rule_id: str, source: str, ids: Any, **named: Any
    ) -> Any:
        preview.calls.append(
            ("copies", org, namespace, rule_id, source, list(ids), named["listed"])
        )
        return dict(preview.copies)

    monkeypatch.setattr(copy_rules.repo, "candidates", candidates)
    monkeypatch.setattr(copy_rules.memory_repo, "rows_at_keys", rows_at_keys)
    monkeypatch.setattr(copy_rules.repo, "copies", copies)
    return preview


async def test_the_destination_is_read_once_at_the_keys_that_are_not_excluded(
    stubbed: Any,
) -> None:
    stubbed.read = [_memory("a"), _memory("b", sensitivity="high"), _memory("c")]
    out = await run()
    assert stubbed.calls == [
        ("candidates", ORG, SOURCE, MAX_CANDIDATES + 1, "namespace"),
        ("rows_at_keys", ORG, TEAM, ["a", "c"]),
        # Every candidate's id, an excluded one included: its copy has not stopped matching.
        ("copies", ORG, TEAM, "runbooks", SOURCE, [mid("a"), mid("b"), mid("c")], STOPPED_LISTED),
    ]
    assert (out.matched, out.would_apply, out.reasons) == (3, 2, {"sensitive": 1})


async def test_a_newer_head_is_evaluated_while_it_still_matches(
    stubbed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the head replaces the row ClickHouse holds: a newer
    one that still meets the conditions is judged as it is now, and one that left them,
    was deleted or is gone is no candidate."""
    from server.memory.store import lifecycle

    stubbed.read = [_memory(key) for key in ("kept", "edited", "untagged", "deleted", "gone")]
    heads = [
        stubbed.read[0],
        _memory("edited", version=2, content_sha256=H2, sensitivity="high"),
        _memory("untagged", version=2, tags=[]),
        _memory("deleted", version=2, tombstoned_at=NOW),
        None,
    ]

    async def authority_heads(rows: list[Any]) -> list[Any]:
        assert rows == stubbed.read
        return heads

    monkeypatch.setattr(lifecycle, "authority_heads", authority_heads)
    out = await run()
    assert _rows(out) == {
        ("kept", "writer", "-"): ("would_apply", ""),
        ("edited", "writer", "-"): ("refused", "sensitive"),
    }
    assert out.matched == 2


async def test_the_audit_row_counts_a_row_past_the_bound_and_carries_no_label_of_it(
    stubbed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that reads one row more than its bound answers `truncated`, which that row
    decides though no outcome names it, a row that carries a removal included. The audit
    row carries no label of it, so it is served to every viewer of the destination, and
    its counts are answered by the reader's label scope of the source alone
    (`copy_rule_audit.counted_sources`). Fails when a candidate's label withholds the
    row."""
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    removal = "finance#0:default_label"
    monkeypatch.setattr(copy_rules, "MAX_CANDIDATES", 1)
    stubbed.read = [_memory("a"), _memory("b", reach_removed=(removal,))]
    out = await run()
    assert op.audit_subject is not None
    subject = op.audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"),
        out.model_dump(mode="json"),
    )
    assert (subject["matched"], subject["truncated"]) == (1, True)
    assert audit_label.FIELD not in subject


async def test_a_newer_head_the_caller_does_not_read_is_no_candidate(
    stubbed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a newer head that carries a removal that lapsed for the
    caller is judged as the caller reads it, as a missing row: no answer names it. Fails
    when the head is kept on the conditions alone."""
    from server.memory.store import lifecycle

    stubbed.read = [_memory("kept"), _memory("lapsed")]
    heads = [stubbed.read[0], _memory("lapsed", version=2, reach_removed=("r9#0:default_label",))]

    async def authority_heads(rows: list[Any]) -> list[Any]:
        return heads

    monkeypatch.setattr(lifecycle, "authority_heads", authority_heads)
    monkeypatch.setattr(label_scope, "_loader", _serves_set_7)
    out = await run()
    assert (_rows(out), out.matched) == ({("kept", "writer", "-"): ("would_apply", "")}, 1)


async def test_the_audit_row_records_counts_and_no_memory(stubbed: Any) -> None:
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    stubbed.read = [_memory("runbook/deploy"), _memory("runbook/secret", status="proposed")]
    out = await run()
    body = out.model_dump(mode="json")
    subject = op.audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"), body
    )
    assert subject == {
        "rule_id": "runbooks",
        "revision": 3,
        "conditions_sha256": copy_rules.hashlib.sha256(CONDITIONS.encode()).hexdigest(),
        "from_namespace": SOURCE,
        "dry_run": True,
        "matched": 2,
        "would_apply": 1,
        "applied": 0,
        "failed": 0,
        "noop": 0,
        "refused": 1,
        "already_copied": 0,
        "pending": 0,
        "truncated": False,
        "reasons": {"pending_review": 1},
        "applied_rows": [],
    }
    recorded = json.dumps(subject)
    for row in body["rows"]:
        for value in (row["memory_key"], row["memory_id"], row["content_sha256"]):
            assert value and value not in recorded


def test_the_op_is_a_writers_audited_preview_reachable_by_name_over_mcp() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all

    assert (op.required_role, op.idempotent, op.audit, op.maturity) == (
        Role.WRITER,
        False,
        True,
        "experimental",
    )
    assert op.audit_subject is copy_rules.run_audit_subject
    assert op.name not in _MCP_HIDDEN_OPS and not listed_under_all(op)
    # A token narrowed below the namespace is refused the op.
    assert not honours_read_scope(op.name)
    fields = {"org", "namespace", "rule_id", "limit", "dry_run", "revision"}
    assert set(MemoryCopyRuleRunInput.model_fields) == fields
    # A call that names neither previews.
    assert MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="r").dry_run is True
    for limit in (0, 1001):
        with pytest.raises(ValueError, match="limit"):
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="r", limit=limit)
