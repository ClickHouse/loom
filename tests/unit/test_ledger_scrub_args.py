"""What a user erasure writes over the `args` map of a request ledger row: `<erased>` over
every entry that names or digests what the call addressed, on the request side and the
result side, over the length of each text the ledger withheld and over the hash an answer
held of a stored text, and nothing over an entry under the name of a count, a flag or a
mode that no op fills with a text, a key or names, or under `source_id`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any, Literal
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field, RootModel

from server.core.errors import ValidationError
from server.core.request_work import RequestWork
from server.erasure.domain.scopes import ERASED
from server.erasure.store import predicates
from server.erasure.store import steps_memory as memory_steps
from server.insights.store.mentor import _SET_VALUE_CHARS
from server.memory.api.models_crud import MemorySetOutput
from server.observability import event_args
from server.observability.consumer import explicit_consumer
from server.observability.event_args import (
    COUNTED_KEYS,
    IDENTIFIER_KEYS,
    IDENTITY_KEYS,
    RESULT_PREFIX,
    TEXT_KEYS,
    UNPLACED_ROW_KEYS,
    WITHHELD_KEY,
    _clip,
    project_args,
    project_result,
    request_work_columns,
    text_digest,
)
from server.observability.ledger import _error_args
from server.operations import content
from server.operations.arguments import known_fields
from server.operations.content import EXTRA, _fields, _scan, _Shape
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_KEY, _PREFIX, _VALUE, _QUERY, _ADDRESS = (
    "notes/one",
    "notes/",
    "plain text",
    "find notes",
    "doc://made-up/one",
)
_MEMORY_ID = "0b0e5a36-58f0-4b55-9a1c-3f3a1b2c4d5e"
_DECIDED, _KIND, _ROLE, _MEMBER = (
    "keep the made-up notes",
    "made-up-kind",
    "made-up-role",
    "made-up-member",
)
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_SOURCE = "made-up-source"
_SCOPE, _CAUSE = "agent:u1", "made-up command"
# A skill, and the hash of the revision a fetch of it is answered.
_SKILL = "made-up-skill"
_FETCHED = hashlib.sha256(b"made-up skill text").hexdigest()
# What the calls send and are answered, the tags as one entry of a row holds them.
_SENT = (
    _KEY,
    _PREFIX,
    _VALUE,
    _QUERY,
    _ADDRESS,
    "a,b",
    _MEMORY_ID,
    _DECIDED,
    _KIND,
    _ROLE,
    _MEMBER,
    _COMMIT,
    _SCOPE,
    _CAUSE,
    _SKILL,
    _FETCHED,
)

_CALLS: dict[str, dict[str, Any]] = {
    "memory.set": {"memory_key": _KEY, "value": _VALUE, "tags": ["a", "b"]},
    "memory.get": {"memory_key": _KEY},
    "memory.search": {"query": _QUERY, "top_k": 5},
    "memory.list": {"prefix": _PREFIX},
    "knowledge.get": {"source_uri": _ADDRESS},
    "skill.get": {"name": _SKILL},
    # Names of a count, a flag or a mode that these ops fill with a text, a key or names.
    # The ledger withholds the outcome of `decision.record`: `_EARLIER_ARGS` holds one as
    # sent.
    "decision.record": {"scenario": _QUERY, "reasoning": _VALUE, "outcome": _DECIDED},
    "task.create": {"inbox": "made-up-inbox", "kind": _KIND, "title": _VALUE},
    "run.begin": {"goal": _VALUE, "role": _ROLE},
    "code.changed_paths": {"base_commit": "0" * 40, "as_of": _COMMIT},
    "memory.ask": {"question": _QUERY},
    "live.source.set_spec": {"name": _MEMBER, "spec": {}},
    "memory.bulk_set": {"items": [{"memory_key": _KEY, "value": _VALUE}]},
    "knowledge.vector_search_set": {
        "vector_class": "conversations",
        "scope": _SCOPE,
        "method": "exact",
    },
    # A call refused with a message that prints an address unquoted.
    "knowledge.bulk_add": {"entries": [{"source_uri": _ADDRESS, "content": _VALUE}] * 2},
}
# What a call is answered, where a row of the case holds entries of its answer.
_ANSWERS: dict[str, Any] = {
    "memory.set": MemorySetOutput(
        version=3,
        memory_id=_MEMORY_ID,
        content_sha256=hashlib.sha256(_VALUE.encode()).hexdigest(),
        status="active",
        namespace="team",
        memory_key=_KEY,
    ),
    "skill.get": {"found": True, "name": _SKILL, "content_sha256": _FETCHED},
    "memory.ask": {"premise_conflict": _KEY},
    "live.source.set_spec": {"removed": [_MEMBER]},
    "memory.bulk_set": {"proposed": [_KEY]},
}
_REFUSED = "knowledge.bulk_add"
_REFUSAL = ValidationError(f"entries name a source_uri more than once: {_ADDRESS}")
# The row that sits in the private stream, of a request that proved a source: no
# projection writes the entry under `source_id`, so `_args` adds it as the ledger does.
_PRIVATE = "knowledge.get"
# The row of a recall: the ledger adds what started it, a fixed word, and the cause its
# client declared. No projection writes the two, so `_args` adds them as the ledger does.
_RECALL = "memory.search"
# The maps of two rows an earlier build wrote, which the ledger keeps beside this build's:
# a text as its digest and length where this build withholds it, the hash of the stored
# value in the answer of a write, and what was decided as sent.
_EARLIER = "earlier/"
_EARLIER_ARGS: dict[str, dict[str, str]] = {
    "memory.set": {
        "_sha256": hashlib.sha256(b"made-up arguments of a set").hexdigest()[:16],
        "memory_key": _KEY,
        "tags": "a,b",
        "value": text_digest(_VALUE),
        "out_content_sha256": hashlib.sha256(_VALUE.encode()).hexdigest(),
        "out_duplicate_of": "",
        "out_memory_key": _KEY,
        "out_status": "active",
    },
    "decision.record": {
        "_sha256": hashlib.sha256(b"made-up arguments of a record").hexdigest()[:16],
        "reasoning": text_digest(_VALUE),
        "outcome": _DECIDED,
    },
}


def _args(op: str, user_id: str) -> dict[str, str]:
    """The `args` map of one call of `op`, as the ledger builds it: the projections of its
    arguments and of its answer, the request's work and a failed call's error."""
    identity = {"org": "org-a", "namespace": "team", "agent": "api", "user_id": user_id}
    args = project_args({**identity, **_CALLS[op]}, OPERATIONS_BY_NAME[op].input_model)
    if op in _ANSWERS:
        args |= project_result(_ANSWERS[op], op_name=op)
    if op == _PRIVATE:
        work = RequestWork(ch_statements=4, marked_sections=[f"team|{_ADDRESS}#intro"])
        args |= request_work_columns(work)
        args |= {"source_id": _SOURCE}
    if op == _REFUSED:
        args |= _error_args(_REFUSAL, keep_error_message=True)
    if op == _RECALL:
        args |= {"recall_trigger": "error", "recall_cause": _CAUSE}
    return args


def _row(
    op: str, *, org: str = "org-a", user_id: str = "u1", earlier: bool = False
) -> dict[str, Any]:
    """The row of one call of `op`: with the map this build's projections write, or the map
    of `_EARLIER_ARGS`."""
    return event_row(
        org=org,
        namespace="team",
        agent="api",
        user_id=user_id,
        operation=op,
        request_id=f"{org}/{user_id}/{_EARLIER if earlier else ''}{op}",
        memory_key=_CALLS[op].get("memory_key", ""),
        success=op != _REFUSED,
        error_code=_REFUSAL.code if op == _REFUSED else "",
        args=_EARLIER_ARGS[op] if earlier else _args(op, user_id),
    )


async def _rows(kept: KeptCH) -> dict[str, dict[str, Any]]:
    rows = await kept.query_all(
        "SELECT * FROM (SELECT * FROM loom.agent_events UNION ALL "
        "SELECT * FROM loom.agent_events_private) ORDER BY request_id"
    )
    return {r["request_id"]: r for r in rows}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_what_each_row_addressed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row a user erasure selects keeps, in any column, a key, a prefix, an
    address, a tag, an id, a decided outcome, a chosen kind or role, a member name, a
    commit, the agent of a scope, the cause of a recall or the name of a skill its call
    sent or was answered, a SHA-256 of one, the hash of the revision a fetch was answered
    or the length of a text the ledger withheld, in a row this build writes or one an
    earlier build wrote; when the message of its failed call stays; when the mentor reads
    a length for a rewritten set; when a count, a flag, a status, an error class, an error
    code, what started a recall or the entry under `source_id` of that row is rewritten
    or an empty entry is filled; or when a row of another user or another org changes."""
    rows = [_row(op) for op in _CALLS] + [_row(op, earlier=True) for op in _EARLIER_ARGS]
    others = [_row("memory.set", user_id="u2"), _row("memory.set", org="org-b")]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    public = [r for r in rows if r["operation"] != _PRIVATE]
    kept.create(insert_sql("loom.agent_events", [*public, *others]))
    # One row sits in the private stream, which the step rewrites too.
    private = [r for r in rows if r["operation"] == _PRIVATE]
    kept.create(insert_sql("loom.agent_events_private", private))
    before = await _rows(kept)
    assert len(before) == len(rows) + len(others)
    # The projections wrote what the expectations below rewrite.
    sent = before["org-a/u1/memory.set"]["args"]
    assert sent["memory_key"] == sent["out_memory_key"] == _KEY and sent["tags"] == "a,b"
    assert sent["out_duplicate_of"] == "" and sent["out_status"] == "active"
    # A withheld text leaves its length, and no entry of its own.
    assert sent[WITHHELD_KEY] == f"value={len(_VALUE)}" and "value" not in sent
    assert before["org-a/u1/skill.get"]["args"]["out_content_sha256"] == _FETCHED
    assert before["org-a/u1/memory.ask"]["args"]["out_premise_conflict"] == _KEY
    assert _ADDRESS in before[f"org-a/u1/{_REFUSED}"]["args"]["error"]
    assert before[f"org-a/u1/{_REFUSED}"]["error_code"] == _REFUSAL.code != ""

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    scrub = memory_steps.scrub_events_by_user
    assert await scrub("org-a", "u1", ["u1"], ["u1"], ch=kept) == len(rows)  # type: ignore[arg-type]
    after = await _rows(kept)

    erased = {
        "memory.set": {
            "_sha256": ERASED,
            WITHHELD_KEY: ERASED,
            "memory_key": ERASED,
            "tags": ERASED,
            "out_conflict_verdict": "",
            "out_dry_run": "false",
            "out_duplicate_of": "",
            "out_memory_id": ERASED,
            "out_memory_key": ERASED,
            "out_noop": "false",
            "out_pinned": "false",
            "out_status": "active",
            "out_version": ERASED,
        },
        "memory.get": {"_sha256": ERASED, "memory_key": ERASED},
        # What started the recall stays beside its rewritten cause.
        "memory.search": {
            "_sha256": ERASED,
            "query": ERASED,
            "top_k": "5",
            "recall_trigger": "error",
            "recall_cause": ERASED,
        },
        "memory.list": {"_sha256": ERASED, "prefix": ERASED},
        # The entry under `source_id` and the counts of the request's work stay as written
        # beside the rewritten addresses.
        "knowledge.get": {
            "_sha256": ERASED,
            "source_uri": ERASED,
            "source_id": _SOURCE,
            "out_ch_statements": "4",
            "out_ch_read_rows": "0",
            "out_ch_read_bytes": "0",
            "out_ch_elapsed_ms": "0.0",
            "out_marked_sections": ERASED,
        },
        # The hash of the revision the fetch was answered.
        "skill.get": {
            "_sha256": ERASED,
            "name": ERASED,
            "out_found": "true",
            "out_name": ERASED,
            "out_content_sha256": ERASED,
        },
        # Every text of the call is withheld: the row holds their lengths alone.
        "decision.record": {WITHHELD_KEY: ERASED},
        "task.create": {"_sha256": ERASED, "kind": ERASED, "title": ERASED},
        "run.begin": {"_sha256": ERASED, "goal": ERASED, "role": ERASED},
        "code.changed_paths": {"_sha256": ERASED, "as_of": ERASED},
        "memory.ask": {"_sha256": ERASED, "question": ERASED, "out_premise_conflict": ERASED},
        "live.source.set_spec": {"_sha256": ERASED, "name": ERASED, "out_removed": ERASED},
        "memory.bulk_set": {"_sha256": ERASED, "items": "1", "out_proposed": ERASED},
        "knowledge.vector_search_set": {"_sha256": ERASED, "scope": ERASED},
        _REFUSED: {WITHHELD_KEY: ERASED, "error_class": "ValidationError", "error": ERASED},
        _EARLIER + "memory.set": {
            "_sha256": ERASED,
            "memory_key": ERASED,
            "tags": ERASED,
            "value": ERASED,
            "out_content_sha256": ERASED,
            "out_duplicate_of": "",
            "out_memory_key": ERASED,
            "out_status": "active",
        },
        _EARLIER + "decision.record": {"_sha256": ERASED, "reasoning": ERASED, "outcome": ERASED},
    }
    assert erased.keys() == {*_CALLS, *(_EARLIER + op for op in _EARLIER_ARGS)}
    for name, expected in erased.items():
        op = name.removeprefix(_EARLIER)
        row, written = after[f"org-a/u1/{name}"], before[f"org-a/u1/{name}"]
        # The map keeps its keys: only values are rewritten.
        assert row["args"].keys() == written["args"].keys(), name
        assert row["args"] == expected, name
        assert row["user_id"] == ERASED, name
        assert row["memory_key"] == (ERASED if "memory_key" in _CALLS[op] else ""), name
        # Every other column, the cost columns among them, is as written.
        rewritten = ("args", "user_id", "memory_key")
        assert {k: v for k, v in row.items() if k not in rewritten} == {
            k: v for k, v in written.items() if k not in rewritten
        }, name
        stored = json.dumps(row, default=str)
        for value in _SENT:
            digest = hashlib.sha256(value.encode()).hexdigest()
            for found in (value, digest, digest[:16]):
                assert found not in stored, (name, found)
    # The column that holds a failed call's code is none the step names.
    assert after[f"org-a/u1/{_REFUSED}"]["error_code"] == _REFUSAL.code
    # The mentor reads no length of a rewritten set, in either row form, and reads the
    # length of the set of the user who stays.
    lengths = await kept.query_all(
        f"SELECT request_id, {_SET_VALUE_CHARS} AS chars FROM loom.agent_events "
        "WHERE org = 'org-a' AND operation = 'memory.set' ORDER BY request_id"
    )
    assert [(r["request_id"], int(r["chars"])) for r in lengths] == [
        (f"org-a/u1/{_EARLIER}memory.set", 0),
        ("org-a/u1/memory.set", 0),
        ("org-a/u2/memory.set", len(_VALUE)),
    ]
    for request_id in ("org-a/u2/memory.set", "org-b/u1/memory.set"):
        assert after[request_id] == before[request_id], request_id


def _call(
    request_id: str,
    op: str,
    sent: dict[str, Any],
    answer: dict[str, Any] | None = None,
    *,
    org: str = "org-a",
    user_id: str = "-",
    subject: str = "ci",
    audience: str = "",
    impersonated_by: str = "",
) -> dict[str, Any]:
    """The row of one call of `op` by `subject`, with the map the projections write of
    what it sent and of what it was answered."""
    identity = {"org": org, "namespace": "a", "agent": "api", "user_id": user_id}
    args = project_args({**identity, **sent}, OPERATIONS_BY_NAME[op].input_model)
    if answer is not None:
        args |= project_result(answer, op_name=op)
    return event_row(
        org=org,
        namespace="a",
        agent="api",
        user_id=user_id,
        subject=subject,
        audience=audience,
        impersonated_by=impersonated_by,
        operation=op,
        request_id=request_id,
        memory_key=sent.get("memory_key", ""),
        args=args,
    )


def _less(row: dict[str, Any], *columns: str) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in columns}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_the_entries_of_other_callers_that_name_the_user(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure does not write `<erased>`, on a row of another caller of
    the org in either stream, over each entry under `subject` or `read_user_id`, on the
    request side or the result side, whose value is one of the spellings that name the
    user and nobody else (the entry list) alone or after `user:`, in any letter case, and
    over the digest of that call's arguments; when it rewrites that row's `user_id`,
    `subject`, `memory_key`, another entry or another column, or an entry that names
    another user beside one that names this one; when the user's own call or a call
    answered to them is not rewritten as a row its columns select, or has an empty entry
    filled; when a spelling of the user's that is not in the entry list, a value that only
    starts with or holds a spelling, a spelling under another name or a row of another
    org selects a row; or when a second run counts or changes a row."""
    grant = {"subject": "u1", "role": "viewer"}
    read = {"found": True, "conflict_verdict": ""}
    own = _call("own", "memory.get", {"memory_key": "notes/one"}, user_id="u1", subject="user:u1")
    answered = _call(
        "answered",
        "memory.get",
        {"memory_key": "notes/one"},
        {**read, "memory_key": "notes/one", "duplicate_of": ""},
        user_id="u2",
        subject="user:u2",
        audience="user:u1",
    )
    named = [
        _call("grant", "grants.create", grant, grant),
        _call("grant-email", "grants.create", {**grant, "subject": "U1@Example.com"}),
        _call("grant-principal", "grants.create", {**grant, "subject": "User:U1@Example.com"}),
        # The answer alone holds a subject.
        _call(
            "invite",
            "grants.invite",
            {"to": "u1", "role": "viewer"},
            {"outcome": "granted", "role": "viewer", "subject": "u1"},
        ),
        _call(
            "pin",
            "memory.get",
            {"memory_key": "notes/two", "read_user_id": "u1"},
            {**read, "memory_key": "notes/two"},
            user_id="u2",
            subject="user:u2",
        ),
        # An address in the entry list alone: an alias the directory admits as the user's.
        _call("grant-alias", "grants.create", {**grant, "subject": "u1.alias@example.com"}),
        # One entry names the user, the other names another user.
        _call(
            "pin-named",
            "memory.get",
            {"memory_key": "notes/two", "read_user_id": "u1", "subject": "u2"},
            user_id="u2",
            subject="user:u2",
        ),
    ]
    # The statement runs on both tables: this row sits in the private one.
    private = _call("revoke", "grants.revoke", {"subject": "u1"})
    others = [
        _call("grant-u2", "grants.create", {**grant, "subject": "u2"}),
        # A spelling of the user's that another account holds: in no entry list.
        _call("grant-held", "grants.create", {**grant, "subject": "u2@example.com"}),
        _call("longer", "grants.create", {**grant, "subject": "u10"}),
        # A spelling under the name of a mode, on an op whose field takes any word there.
        _call("other-role", "run.begin", {"goal": "plain text", "role": "u1"}),
        _call("group", "grants.create", {**grant, "subject": "group:u1"}),
        _call("other-key", "skill.get", {"name": "u1"}),
        _call("org-b", "grants.create", grant, grant, org="org-b"),
    ]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", [own, answered, *named, *others]))
    kept.create(insert_sql("loom.agent_events_private", [private]))
    before = await _rows(kept)
    assert len(before) == 10 + len(others)
    # The projections wrote what the expectations below rewrite and keep.
    assert before["grant"]["args"]["subject"] == before["grant"]["args"]["out_subject"] == "u1"
    assert "subject" not in before["invite"]["args"]
    assert before["pin"]["args"]["read_user_id"] == "u1"
    assert before["pin"]["args"]["out_conflict_verdict"] == ""
    assert before["answered"]["args"]["out_duplicate_of"] == ""
    assert before["pin-named"]["args"]["subject"] == "u2"
    assert before["grant-held"]["args"]["subject"] == "u2@example.com"
    assert before["other-role"]["args"]["role"] == before["other-key"]["args"]["name"] == "u1"

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    # The user's spellings, which the columns are matched by, and the entry list: the
    # address another account holds is left out of it, and the alias is in it alone.
    spellings = ["u1", "u1@example.com", "u2@example.com"]
    naming = ["u1", "u1.alias@example.com", "u1@example.com"]
    scrub = memory_steps.scrub_events_by_user
    assert await scrub("org-a", "u1", spellings, naming, ch=kept) == 10  # type: ignore[arg-type]
    after = await _rows(kept)

    granted = {"_sha256": ERASED, "role": "viewer", "subject": ERASED}
    rewritten = {
        "grant": {**granted, "out_role": "viewer", "out_subject": ERASED},
        "grant-email": granted,
        "grant-principal": granted,
        "invite": {
            "_sha256": ERASED,
            "role": "viewer",
            "out_outcome": "granted",
            "out_role": "viewer",
            "out_subject": ERASED,
        },
        "revoke": {"_sha256": ERASED, "subject": ERASED},
        # The key the call read stays, in the column and in both entries.
        "pin": {
            "_sha256": ERASED,
            "memory_key": "notes/two",
            "read_user_id": ERASED,
            "out_found": "true",
            "out_conflict_verdict": "",
            "out_memory_key": "notes/two",
        },
        "grant-alias": granted,
        # The `subject` that names another user is as written.
        "pin-named": {
            "_sha256": ERASED,
            "memory_key": "notes/two",
            "read_user_id": ERASED,
            "subject": "u2",
        },
    }
    assert rewritten.keys() == {r["request_id"] for r in (*named, private)}
    for name, expected in rewritten.items():
        row, written = after[name], before[name]
        # The map keeps its keys: only values are rewritten.
        assert row["args"].keys() == written["args"].keys(), name
        assert row["args"] == expected, name
        # Every column but `args` is as written: the caller's `user_id` and `subject`,
        # the `memory_key` and the cost columns among them.
        assert _less(row, "args") == _less(written, "args"), name
    assert (after["pin"]["user_id"], after["pin"]["memory_key"]) == ("u2", "notes/two")
    assert (after["grant"]["user_id"], after["grant"]["subject"]) == ("-", "ci")

    # The user's own call loses its `user_id` and `subject`, and what it pointed at.
    row, written = after["own"], before["own"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, ERASED, ERASED)
    assert row["args"] == {"_sha256": ERASED, "memory_key": ERASED}
    columns = ("args", "user_id", "subject", "memory_key")
    assert _less(row, *columns) == _less(written, *columns)
    # A call answered to the user keeps its caller and loses the audience and what it
    # pointed at: every listed entry that is not empty.
    row, written = after["answered"], before["answered"]
    assert (row["user_id"], row["subject"]) == ("u2", "user:u2")
    assert (row["audience"], row["memory_key"]) == (ERASED, ERASED)
    assert row["args"] == {
        "_sha256": ERASED,
        "memory_key": ERASED,
        "out_found": "true",
        "out_conflict_verdict": "",
        "out_duplicate_of": "",
        "out_memory_key": ERASED,
    }
    columns = ("args", "audience", "memory_key")
    assert _less(row, *columns) == _less(written, *columns)

    for other in others:
        assert after[other["request_id"]] == before[other["request_id"]], other["request_id"]
    # A second run selects none of the rows the first rewrote.
    assert await scrub("org-a", "u1", spellings, naming, ch=kept) == 0  # type: ignore[arg-type]
    assert await _rows(kept) == after


def _labels(person: str, **fields: Any) -> str:
    """A ledger row's labels (`row_labels`) whose one label entry names `person` among the
    namespaces its row came from, with `fields` beside the entries, as the ledger stores
    them."""
    entry = {
        "input_namespaces": [f"user:{person}"],
        "label_set_id": 3,
        "namespace": "a~derived",
        "reach_removed": [],
    }
    return json.dumps({**fields, "row_labels": [entry]}, sort_keys=True)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_leaves_no_label_that_names_the_user(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure leaves, on the ledger row of the user's own call or on
    another caller's row whose labels name the user, labels that name the user or the key
    of the per-item decision the call read, or writes labels every reader is served (an
    empty value, or `<erased>`, which is no label entry): it writes an entry no reader is
    served, of the row's namespace. A row whose labels name another user, or that carries
    none, is as written, and a second run counts none."""
    from server.core import audit_label

    own = _call("own", "memory.get", {"memory_key": "notes/one"}, user_id="u1", subject="user:u1")
    own["row_labels"] = _labels("u9", memory_key="decisions/one")
    named = _call("named", "memory.get", {"memory_key": "notes/two"}, user_id="u2")
    named["row_labels"] = _labels("U1@Example.com")
    other = _call("other", "memory.get", {"memory_key": "notes/two"}, user_id="u2")
    other["row_labels"] = _labels("u2")
    plain = _call("plain", "memory.get", {"memory_key": "notes/two"}, user_id="u2")
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", [own, other, plain]))
    kept.create(insert_sql("loom.agent_events_private", [named]))
    before = await _rows(kept)

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    spellings = ["u1", "u1@example.com"]
    scrub = memory_steps.scrub_events_by_user
    assert await scrub("org-a", "u1", spellings, spellings, ch=kept) == 2  # type: ignore[arg-type]
    after = await _rows(kept)
    unread = json.loads(json.dumps({audit_label.FIELD: [audit_label.unread_entry("a")]}))
    for name in ("own", "named"):
        assert json.loads(after[name]["row_labels"]) == unread, name
    assert _less(after["named"], "row_labels", "args") == _less(
        before["named"], "row_labels", "args"
    )
    for name in ("other", "plain"):
        assert after[name] == before[name], name
    assert await scrub("org-a", "u1", spellings, spellings, ch=kept) == 0  # type: ignore[arg-type]
    assert await _rows(kept) == after


def _unread_of(namespace: str) -> Any:
    """The labels an erasure writes on a ledger row of `namespace`, as stored."""
    from server.core import audit_label

    return json.loads(json.dumps({audit_label.FIELD: [audit_label.unread_entry(namespace)]}))


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_person_erasure_leaves_no_label_on_the_rows_it_scrubs(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person erasure leaves, on a ledger row that names the person, the labels
    the row was filed with (a per-item decision's key, an entry that names the person), or
    writes labels every reader is served: it writes the unread entry of the row's
    namespace, as it rewrites what the row pointed at. A row that names someone else, or
    that carries no labels, keeps its labels, and a second run counts none."""
    person = "fay@example.com"
    spoke = _call("spoke", "memory.get", {"memory_key": "notes/one"}, subject=person)
    spoke["row_labels"] = _labels(person, memory_key="decisions/one")
    heard = _call("heard", "memory.get", {"memory_key": "notes/two"}, subject="-", audience=person)
    other = _call("other", "memory.get", {"memory_key": "notes/two"}, user_id="u2")
    other["row_labels"] = _labels("u2")
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", [spoke, other]))
    kept.create(insert_sql("loom.agent_events_private", [heard]))
    before = await _rows(kept)

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    scrub = memory_steps.scrub_speaker_events
    assert await scrub("org-a", ["a"], [person], ch=kept) == 2  # type: ignore[arg-type]
    after = await _rows(kept)
    assert json.loads(after["spoke"]["row_labels"]) == _unread_of("a")
    assert (after["spoke"]["subject"], after["spoke"]["memory_key"]) == (ERASED, ERASED)
    assert after["heard"]["row_labels"] == "" and after["heard"]["audience"] == ERASED
    assert after["other"] == before["other"]
    assert await scrub("org-a", ["a"], [person], ch=kept) == 0  # type: ignore[arg-type]
    assert await _rows(kept) == after


def _scrubbed_by_an_older_build(request_id: str, **columns: Any) -> dict[str, Any]:
    """A ledger row of namespace `a` as an erasure of a build that knows no labels leaves
    it: `columns` (the identity columns it rewrote), what the row pointed at rewritten, and
    the labels it was filed with, a per-item decision's key and an entry that names the
    person, in place."""
    row = _call(request_id, "memory.get", {"memory_key": "notes/one"}, **columns)
    row["memory_key"] = ERASED
    row["args"] = {
        k: ERASED if k in memory_steps.ARGS_SCRUB_KEYS and v else v for k, v in row["args"].items()
    }
    row["row_labels"] = _labels("u9", memory_key="decisions/one")
    return row


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("erasure", ["user", "person"])
async def test_an_erasure_clears_the_labels_an_older_build_s_erasure_left(
    erasure: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure in the org, or a person erasure in the row's namespace,
    leaves the labels an erasure of a build that knows no labels left on a row it scrubbed
    (one whose `user_id`, `subject`, `audience` or `impersonated_by` it rewrote to
    `<erased>`), or rewrites anything else on it: while both builds serve, and after a
    rollback, such a row keeps the key of the per-item decision its call read, which no
    erasure would find by the person's columns again. A row that carries labels and no
    rewritten column, one that carries none, one whose labels an erasure already rewrote,
    and one in a namespace the person erasure does not scope keep what they hold, and a
    second run counts none."""
    left = [
        _scrubbed_by_an_older_build("own", user_id=ERASED, subject=ERASED),
        _scrubbed_by_an_older_build("heard", user_id="u2", audience=ERASED),
        _scrubbed_by_an_older_build("carried", user_id="u2", impersonated_by=ERASED),
    ]
    kept_rows = [
        _call("labelled", "memory.get", {"memory_key": "notes/two"}, user_id="u2"),
        _call("plain", "memory.get", {"memory_key": "notes/two"}, user_id=ERASED),
        _call("done", "memory.get", {"memory_key": "notes/two"}, user_id=ERASED),
        _scrubbed_by_an_older_build("elsewhere", user_id=ERASED),
    ]
    kept_rows[0]["row_labels"] = _labels("u2")
    kept_rows[2]["row_labels"] = json.dumps(_unread_of("a"), sort_keys=True)
    kept_rows[3]["namespace"] = "b"
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", [*left[:2], *kept_rows]))
    kept.create(insert_sql("loom.agent_events_private", left[2:]))
    before = await _rows(kept)

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)

    async def scrub() -> int:
        if erasure == "user":
            spellings = ["u7", "u7@example.com"]
            return await memory_steps.scrub_events_by_user(
                "org-a",
                "u7",
                spellings,
                spellings,
                ch=kept,  # type: ignore[arg-type]
            )
        return await memory_steps.scrub_speaker_events(
            "org-a",
            ["a"],
            ["fay@example.com"],
            ch=kept,  # type: ignore[arg-type]
        )

    taken = {"own", "heard", "carried"} | ({"elsewhere"} if erasure == "user" else set())
    assert await scrub() == len(taken)
    after = await _rows(kept)
    for name, row in after.items():
        if name in taken:
            assert json.loads(row["row_labels"]) == _unread_of(row["namespace"]), name
            assert _less(row, "row_labels") == _less(before[name], "row_labels"), name
        else:
            assert row == before[name], name
    assert await scrub() == 0
    assert await _rows(kept) == after


# A sign-up address of 254 characters, and another that differs in its first characters.
_LONG = "u1." + "x" * 56 + "@" + ("d" * 60 + ".") * 3 + "example.com"
_LONG_OTHER = "u2." + _LONG[3:]
# Two more, of exactly 200 characters and of 201.
_AT_BOUND, _PAST_BOUND = (
    "u1." + "x" * 56 + "@" + ("d" * 60 + ".") * 2 + "d" * n + ".example.com" for n in (6, 7)
)
# One typed in upper case with one `İ`: 200 characters as typed and 201 lower-cased.
_DOTTED = "U1." + "X" * 55 + "İ@" + ("D" * 60 + ".") * 2 + "D" * 6 + ".EXAMPLE.COM"


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_the_subject_and_the_carrier_that_name_the_user(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure does not write `<erased>`, on a row of the org in either
    stream, over a `subject` that is, in any letter case, one of the spellings that name
    the user and nobody else (the entry list) and over what that row pointed at, with or
    without a `user_id`; over an `impersonated_by` that is such a spelling, in any letter
    case, and over what that row pointed at, where the `subject` is the user's own
    `user:<id>` or no end user's; or over an entry under `subject` whose value is such a
    spelling, alone or after `user:`, whole or as the ledger stored it cut; when a row
    selected by its `subject` loses a `user_id` that is not the user's id or an
    `impersonated_by` that does not name the user; when a row selected by its
    `impersonated_by` loses its `subject` or its `user_id`; when the step rewrites the
    `impersonated_by` of a row whose `subject` is another end user's; when a spelling
    that is not in the entry list, a service account, a value that only starts with a
    spelling, another cut address or a row of another org selects a row; or when a second
    run counts or changes a row."""
    get = {"memory_key": "notes/one"}
    grant = {"subject": _LONG, "role": "viewer"}
    by_subject = [
        _call("own", "memory.get", get, subject="u1"),
        _call("own-address", "memory.get", get, subject="U1@Example.com"),
        _call("own-labelled", "memory.get", get, subject="u1", user_id="u2"),
        _call("own-pinned", "memory.get", get, subject="u1", user_id="u1"),
        _call("carried-for", "memory.get", get, subject="u1", impersonated_by="ci"),
        # A column holds a long spelling whole.
        _call("own-long", "memory.get", get, subject=_LONG.upper()),
    ]
    # The statement runs on both tables: this row sits in the private one.
    private = _call("own-private", "memory.get", get, subject="u1")
    carried_by = [
        _call("carried-by", "memory.get", get, subject="u2", impersonated_by="u1"),
        _call(
            "carried-by-address", "memory.get", get, subject="u2", impersonated_by="U1@Example.com"
        ),
    ]
    # The user's own end-user row, whose `impersonated_by` is spelled as the user's id.
    end_user = _call(
        "own-end-user", "memory.get", get, user_id="u1", subject="user:u1", impersonated_by="u1"
    )
    # The user's own end-user row whose `impersonated_by` is no such spelling.
    issued = _call(
        "own-issued", "memory.get", get, user_id="u1", subject="user:u1", impersonated_by="ci"
    )
    cut = [
        _call("grant-long", "grants.create", grant),
        _call("grant-long-principal", "grants.create", {**grant, "subject": "User:" + _LONG}),
        _call("grant-past-bound", "grants.create", {**grant, "subject": _PAST_BOUND}),
    ]
    whole = [
        _call("grant-at-bound", "grants.create", {**grant, "subject": _AT_BOUND}),
        _call("grant-dotted", "grants.create", {**grant, "subject": _DOTTED}),
    ]
    others = [
        _call("end-user", "memory.get", get, user_id="u2", subject="user:u2", impersonated_by="u1"),
        # A spelling of the user's that another account holds: in no entry list.
        _call("held", "memory.get", get, subject="u2@example.com"),
        _call("service", "memory.get", get, subject="sa:u1"),
        _call("longer", "memory.get", get, subject="u10"),
        _call("carried-other", "memory.get", get, subject="u2", impersonated_by="ci"),
        _call("grant-long-other", "grants.create", {**grant, "subject": _LONG_OTHER}),
        # Another address that shares its first 199 characters with the one of exactly 200.
        _call(
            "grant-at-bound-other",
            "grants.create",
            {**grant, "subject": _AT_BOUND[:199] + "-of-u2.example.com"},
        ),
        _call("org-b", "memory.get", get, subject="u1", org="org-b"),
    ]
    selected = [*by_subject, private, *carried_by, end_user, issued, *cut, *whole]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(
        insert_sql("loom.agent_events", [r for r in (*selected, *others) if r is not private])
    )
    kept.create(insert_sql("loom.agent_events_private", [private]))
    before = await _rows(kept)
    assert len(before) == len(selected) + len(others) == 24
    # The projection stored each identifier of more than 200 characters cut at the
    # ledger's bound, and one of exactly 200 as typed whole.
    assert len(_LONG) == len(_LONG_OTHER) == 254
    assert (len(_AT_BOUND), len(_PAST_BOUND)) == (200, 201)
    assert (len(_DOTTED), len(_DOTTED.lower())) == (200, 201)
    for name in (*(r["request_id"] for r in cut), "grant-long-other", "grant-at-bound-other"):
        stored = before[name]["args"]["subject"]
        assert (len(stored), stored[-1]) == (200, "…"), name
    assert before["grant-past-bound"]["args"]["subject"] == _PAST_BOUND[:199] + "…"
    assert before["grant-at-bound-other"]["args"]["subject"] == _AT_BOUND[:199] + "…"
    assert before["grant-at-bound"]["args"]["subject"] == _AT_BOUND
    assert before["grant-dotted"]["args"]["subject"] == _DOTTED

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    # The entry list, which the `subject` and `impersonated_by` columns and the entries
    # are matched by, lower-cased: the address another account holds is left out of it.
    naming = ["u1", "u1@example.com", _LONG, _AT_BOUND, _PAST_BOUND, _DOTTED.lower()]
    spellings = [*naming, "u2@example.com"]
    scrub = memory_steps.scrub_events_by_user
    assert len(selected) == 16
    assert await scrub("org-a", "u1", spellings, naming, ch=kept) == len(selected)  # type: ignore[arg-type]
    after = await _rows(kept)

    pointed_at = {"_sha256": ERASED, "memory_key": ERASED}
    # A row its `subject` selects loses the `subject` and what it pointed at, and keeps
    # a `user_id` that is not the user's id and an `impersonated_by` that names another.
    user_ids = {"own-labelled": "u2", "own-pinned": ERASED}
    columns = ("args", "subject", "memory_key", "user_id")
    for name in (r["request_id"] for r in (*by_subject, private)):
        row, written = after[name], before[name]
        assert (row["subject"], row["memory_key"]) == (ERASED, ERASED), name
        assert row["args"] == pointed_at, name
        assert row["user_id"] == user_ids.get(name, "-"), name
        assert _less(row, *columns) == _less(written, *columns), name
    assert after["carried-for"]["impersonated_by"] == "ci"
    # The user's own end-user row loses its `user_id`, its `subject`, an `impersonated_by`
    # that is such a spelling and what it pointed at.
    row, written = after["own-end-user"], before["own-end-user"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, ERASED, ERASED)
    assert (row["args"], row["impersonated_by"]) == (pointed_at, ERASED)
    assert _less(row, *columns, "impersonated_by") == _less(written, *columns, "impersonated_by")
    # It keeps an `impersonated_by` that is no such spelling.
    row, written = after["own-issued"], before["own-issued"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, ERASED, ERASED)
    assert (row["args"], row["impersonated_by"]) == (pointed_at, "ci")
    assert _less(row, *columns) == _less(written, *columns)
    # A call the user's token carried loses the `impersonated_by`, in any letter case, and
    # what it pointed at, and keeps the subject it was carried for.
    columns = ("args", "impersonated_by", "memory_key")
    for name in (r["request_id"] for r in carried_by):
        row, written = after[name], before[name]
        assert (row["impersonated_by"], row["memory_key"]) == (ERASED, ERASED), name
        assert (row["args"], row["subject"], row["user_id"]) == (pointed_at, "u2", "-"), name
        assert _less(row, *columns) == _less(written, *columns), name
    # A row selected by an entry alone, stored whole or cut, loses that entry and the
    # digest of its arguments, and keeps its caller.
    for name in (r["request_id"] for r in (*cut, *whole)):
        row, written = after[name], before[name]
        assert row["args"] == {"_sha256": ERASED, "role": "viewer", "subject": ERASED}, name
        assert _less(row, "args") == _less(written, "args"), name
        assert (row["user_id"], row["subject"]) == ("-", "ci"), name

    for other in others:
        assert after[other["request_id"]] == before[other["request_id"]], other["request_id"]
    assert await scrub("org-a", "u1", spellings, naming, ch=kept) == 0  # type: ignore[arg-type]
    assert await _rows(kept) == after


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_subject_that_starts_with_the_end_user_prefix_is_matched_by_the_id_alone(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure whose user id starts with `user:` does not rewrite a row
    filed under that id as a row its `user_id` selects, or a row whose `subject` is
    `user:` and that id as the user's own end-user row; when a row its `user_id` selects
    loses a `subject` that starts with `user:` and is not `user:` and that id; when it
    counts or rewrites a row filed under another id whose `subject` is that id as given;
    or when a second run counts or changes a row."""
    get = {"memory_key": "notes/one"}
    rows = [
        # The end user `u1`: its `subject` is the id of the erasure as given.
        _call("end-user", "memory.get", get, user_id="u1", subject="user:u1"),
        _call("filed", "memory.get", get, user_id="user:u1"),
        # A row filed under the id by the end user `u1`.
        _call("filed-as", "memory.get", get, user_id="user:u1", subject="user:u1"),
        _call("own-end-user", "memory.get", get, user_id="user:u1", subject="user:user:u1"),
    ]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", rows))
    before = await _rows(kept)
    assert len(before) == 4

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    # Both lists hold the id, which starts with `user:`.
    naming = spellings = ["user:u1"]
    scrub = memory_steps.scrub_events_by_user
    assert await scrub("org-a", "user:u1", spellings, naming, ch=kept) == 3  # type: ignore[arg-type]
    after = await _rows(kept)

    pointed_at = {"_sha256": ERASED, "memory_key": ERASED}
    columns = ("args", "subject", "memory_key", "user_id")
    # The row filed under the id loses its `user_id` and what it pointed at, and keeps
    # its caller's `subject`.
    row, written = after["filed"], before["filed"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, "ci", ERASED)
    assert row["args"] == pointed_at
    assert _less(row, *columns) == _less(written, *columns)
    # A row the `user_id` selects keeps a `subject` that starts with `user:` and is not
    # `user:` and the id.
    row, written = after["filed-as"], before["filed-as"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, "user:u1", ERASED)
    assert row["args"] == pointed_at
    assert _less(row, *columns) == _less(written, *columns)
    # The user's own end-user row loses its `user_id`, its `subject` and what it pointed
    # at.
    row, written = after["own-end-user"], before["own-end-user"]
    assert (row["user_id"], row["subject"], row["memory_key"]) == (ERASED, ERASED, ERASED)
    assert row["args"] == pointed_at
    assert _less(row, *columns) == _less(written, *columns)
    # The row filed under `u1` reads as written.
    assert after["end-user"] == before["end-user"]
    assert await scrub("org-a", "user:u1", spellings, naming, ch=kept) == 0  # type: ignore[arg-type]
    assert await _rows(kept) == after


def test_the_scrub_list_follows_the_classification() -> None:
    """Fails when the list an erasure rewrites lacks a key that names or digests what a
    call addressed, under its own name or the result prefix, or holds an identity column,
    `source_id`, or the name of a count, a flag or a mode that no op fills with a text, a
    key or names; when a scrub statement lacks a listed name or rewrites an empty entry;
    when the entries a user erasure matches by value on every row of the org are others
    than `subject` and `read_user_id` on each side, or one of them is not in the list;
    when the entry term, the `subject` term or the `impersonated_by` term binds another
    list than `naming`, the `audience` term binds another than `spellings`, or a column
    term is missing from the columns that select a row; when the `subject` term takes a
    subject that starts with `user:`; when the user scrub's statement does not assign
    `impersonated_by`; when the entry term lacks the ledger's bound or its mark of a cut
    identifier; or when the person scrub's statement or its predicate, or the namespace
    scrub's statement, holds `mapExists(` or `impersonated_by`."""
    listed = set(memory_steps.ARGS_SCRUB_KEYS)
    assert len(listed) == len(memory_steps.ARGS_SCRUB_KEYS)
    for name in (
        "_sha256",
        WITHHELD_KEY,
        "value",
        "query",
        "source_uri",
        "prefix",
        "tags",
        "out_memory_key",
        "out_memory_id",
        "out_content_sha256",
        "out_marked_sections",
        "out_document_sections",
        "out_doc_sets",
        "recall_cause",
        "error",
        "outcome",
        "out_premise_conflict",
        "kind",
        "role",
        "out_removed",
        "out_proposed",
        "as_of",
        "scope",
    ):
        assert name in listed, name
    for name in (
        "source_id",
        "out_source_id",
        "top_k",
        "error_class",
        "recall_trigger",
        "out_status",
        "out_noop",
        "out_ch_statements",
    ):
        assert name not in listed, name
    named = memory_steps._ARGS_NAMED
    assert named <= UNPLACED_ROW_KEYS
    for name in memory_steps._ARGS_LEDGER | memory_steps._ARGS_WORK:
        assert {name, RESULT_PREFIX + name} <= listed, name
    for name in (UNPLACED_ROW_KEYS - named) | COUNTED_KEYS | IDENTITY_KEYS:
        assert not {name, RESULT_PREFIX + name} & listed, name
    for name in ((IDENTIFIER_KEYS - UNPLACED_ROW_KEYS) | TEXT_KEYS | named) - {"source_id"}:
        assert {name, RESULT_PREFIX + name} <= listed, name
    for statement in (memory_steps._USER_EVENTS_SCRUB, memory_steps._SPEAKER_EVENTS_SCRUB):
        assert "AND v != ''" in statement
        for name in listed:
            assert f"'{name}'" in statement, name
    assert memory_steps.ARGS_USER_KEYS == (
        "out_read_user_id",
        "out_subject",
        "read_user_id",
        "subject",
    )
    assert set(memory_steps.ARGS_USER_KEYS) <= listed
    assert memory_steps._ARGS_USER <= IDENTIFIER_KEYS - UNPLACED_ROW_KEYS
    assert "mapExists(" in memory_steps._USER_EVENTS
    for name in memory_steps.ARGS_USER_KEYS:
        assert f"'{name}'" in memory_steps._USER_EVENTS, name
    # An entry, a `subject` and an `impersonated_by` are matched by the entry list alone,
    # and an `audience` by the user's spellings.
    entry, by_column = memory_steps._ENTRY_NAMES_USER, memory_steps._USER_BY_COLUMN
    assert "{naming:Array(String)}" in entry and "{spellings:" not in entry
    audience = predicates.EVENT_AUDIENCE_USER
    assert "{spellings:Array(String)}" in audience and "{naming:" not in audience
    assert audience in by_column
    for term in (predicates.EVENT_SUBJECT_USER, predicates.EVENT_CARRIED_BY_USER):
        assert "{naming:Array(String)}" in term and "{spellings:" not in term
        assert term in by_column
    # The list matches no `subject` that starts with `user:`.
    assert predicates.EVENT_SUBJECT_USER.startswith("(NOT startsWith(subject, 'user:') AND ")
    assert "impersonated_by = if(" in memory_steps._USER_EVENTS_SCRUB
    # An entry is matched as the ledger stored it: cut at its bound, with its mark.
    assert _clip("x" * 201) == "x" * 199 + "…"
    assert "lengthUTF8(f) > 200, concat(substringUTF8(f, 1, 199), '…')" in entry
    for statement in (memory_steps._SPEAKER_EVENTS_SCRUB, memory_steps.SPEAKER_EVENTS):
        assert "mapExists(" not in statement
        assert "impersonated_by" not in statement


# The words of a row key (its parts between `_`) that name a principal.
_PRINCIPAL_WORDS = frozenset(
    "user users subject subjects member members owner owners assignee assignees actor "
    "person persons people principal principals author authors email emails login handle "
    "account accounts reviewer reviewers participant participants speaker recipient "
    "requester grantee invitee approver creator maker steward stewards human identity "
    "behalf by to for who whom".split()
)
# The row keys with such a word whose entry holds no user by value: what each holds.
_NO_USER_BY_VALUE: dict[str, str] = {
    "user_request": (
        "the digest and the length of a text `run.begin` sent: rewritten on the user's own "
        "rows as a text key"
    ),
}


def _with_a_principal_word(keys: Iterable[str]) -> set[str]:
    return {key for key in keys if _PRINCIPAL_WORDS & set(key.split("_"))}


def test_every_row_key_with_a_principal_word_is_matched_by_value_or_reviewed() -> None:
    """Fails when a key a ledger row can hold has a word that names a principal and is
    neither in `steps_memory._ARGS_USER`, the names a user erasure matches by value on
    every row of the org, nor in `_NO_USER_BY_VALUE` with what its entry holds; or when
    `_NO_USER_BY_VALUE` holds a key of `_ARGS_USER` or a key no row holds. Whoever adds
    such a key adds it to `_ARGS_USER` where an entry under it holds a user, or to
    `_NO_USER_BY_VALUE` with what it holds. The limit of this case: a user id sent under a
    key with no such word (`name`, `entity`) is not found."""
    made_up = ("owner_id", "assigned_to", "approved_by", "top_k", "memory_id")
    assert _with_a_principal_word(made_up) == {"owner_id", "assigned_to", "approved_by"}
    row_keys = IDENTIFIER_KEYS | TEXT_KEYS | COUNTED_KEYS
    found = _with_a_principal_word(row_keys)
    assert sorted(found - memory_steps._ARGS_USER - _NO_USER_BY_VALUE.keys()) == []
    assert sorted(_NO_USER_BY_VALUE.keys() & memory_steps._ARGS_USER) == []
    assert sorted(_NO_USER_BY_VALUE.keys() - row_keys) == []


_WORD = "a word of Loom's code, a stored state or the echo of the request's mode or label"
_MAP = "a map: a row holds one as numbers under names of Loom's code, or not at all"
_LABEL = (
    "a mode or a label of the client or the deployment by intent, as the call sent it where "
    "the op's field takes it, and under `consumer` the tag as the server reads it of the call"
)
_CLASS = "a traffic class word, as the server reads it of the call, or no entry"
_AS_WRITTEN = "stays as written: the cost reports and a source's spend group by it"
_STAMP = (
    "the ledger's own entry, the source the request proved: no argument is copied under it, "
    "and it stays as written"
)
_RERANKER = (
    "a reranker's name, as the call sent it where the op's field takes it and the name is at "
    "most 200 characters of letters, digits and `._:/-`: the empty name, `none`, a builtin "
    "alone or with a model's or an alias's name, or a configured endpoint's name"
)
# The entries under a kept name that the scrub leaves as written: what each holds, and the
# ops whose field of that name, of a type that can hold text, was read to say so.
_REVIEWED: dict[str, tuple[str, str]] = {
    "build": (_LABEL, "ui.vitals"),
    "consumer": (
        _LABEL,
        "cost.record_turns cost.agent_summary ops.capabilities run.begin code.search code.ask "
        "code.symbol code.edit_context code.callers code.callees code.impact code.test_gate "
        "code.test_home code.bisect_candidates code.backport_gap code.backport_gaps "
        "code.blame_range code.why code.catch_up code.branch.diff code.setting_facts "
        "code.conventions code.symbol_history code.first_build code.coverage_claim "
        "code.review_brief code.grep code.read code.tests_for code.files code.enclosing "
        "code.outline code.verify code.verify_citations code.path_guards code.trace "
        "code.context_pack code.examples code.history code.pr_check code.map code.outcome "
        "code.index_status code.changed_paths code.repos code.index_errors code.recent_commits "
        "code.coverage code.context_packs code.refresh code.scip_ingest code.scip_status "
        "code.paths_ingest code.paths_status code.reindex code.calibrate code.coverage.watch "
        "code.coverage.unwatch code.diagram code.hook_events code.rename_plan",
    ),
    "mid_model": (_LABEL, "memory.ask"),
    "mid_routes": (_LABEL, "memory.ask"),
    "out_abstain_code": (_WORD, "knowledge.search search.query"),
    "out_action": (_WORD, "memory.apply"),
    "out_attribution_note": (_WORD, "memory.ask"),
    "out_conflict_verdict": (
        _WORD,
        "memory.get memory.set memory.pin memory.update memory.update_by_id "
        "memory.apply_everywhere",
    ),
    "out_coverage": (_MAP, "knowledge.get knowledge.ingest_status"),
    "out_decision": (_WORD, "memory.dedup_resolve knowledge.dedup_resolve"),
    "out_deep_reason": (_WORD, "memory.ask"),
    "out_format": (_WORD, "knowledge.get knowledge.ingest_status knowledge.source.worker.put"),
    "out_grounding": (_WORD, "memory.brief"),
    "out_mode": (_WORD, "context.pack policy.list policy.check curator.status"),
    "out_observation_date_source": (_WORD, "memory.set_from_messages"),
    "out_on_expire": (_WORD, "memory.get memory.get_by_id"),
    "out_premise_verdict": (_WORD, "memory.ask"),
    "out_prompt_blocks": (_MAP, "memory.ask"),
    "out_reason_counts": (_MAP, "knowledge.citations.check"),
    "out_reinforcement": (_WORD, "memory.search"),
    "out_rerank": (_MAP, "tracker.duplicate_check"),
    "out_route": (_WORD, "code.search ui.vitals"),
    "out_route_reason": (_WORD, "memory.ask"),
    "out_sections": (_MAP, "context.pack code.review_brief tracker.answer"),
    "out_segmenter": (_WORD, "memory.set_from_messages"),
    "out_skipped_reason": (_WORD, "observe.record"),
    "out_source_id": (
        _AS_WRITTEN,
        "knowledge.source.worker.commit knowledge.source.worker.renew "
        "knowledge.source.worker_assign knowledge.source.worker_assign_preview "
        "knowledge.source.worker_register knowledge.query_history.add live.source.add "
        "live.source.rotate live.source.check live.source.approve "
        "knowledge.source.presenter_set",
    ),
    "out_state_counts": (_MAP, "knowledge.citations.check"),
    "out_status": (
        _WORD,
        "memory.get memory.set memory.pin memory.get_by_id memory_schema.register "
        "memory_schema.propose memory_schema.approve knowledge.source.worker.claim "
        "knowledge.source.worker.commit knowledge.source.worker.put "
        "knowledge.source.worker.put_identities knowledge.source.push_configure "
        "knowledge.source.push_status knowledge.source.push_confirm decision.review "
        "namespace.join namespace.register_ontology org.register_ontology code.scip_status "
        "code.paths_status memory.user_corrections.accept",
    ),
    "out_verdict_counts": (_MAP, "knowledge.citations.check"),
    "rerank": (
        _RERANKER,
        "memory.search memory.search_trace knowledge.search search.query code.search code.ask",
    ),
    "route": (_LABEL, "ui.vitals"),
    "source_id": (_STAMP, "audit.reads knowledge.source.presenter_set"),
    "traffic_class": (_CLASS, "cost.summary"),
}

# The leaves the content walk takes as holding no text, without the id type: a row holds
# an id as the text the call sent.
_NO_TEXT = tuple(leaf for leaf in content._NO_TEXT if leaf is not UUID)


def _holds_text(annotation: Any) -> bool:
    """Whether a row can hold text of a field of this type, by the walk that classifies the
    content of every op's answer, read more widely in two places: an id is text, and so is
    a nested model a row holds as text, a `RootModel` or one that allows undeclared keys.
    A number, a flag, a time, an enum, a `Literal`, any other model, and an optional or a
    list of those hold none; an alias is read as the type it names."""
    shape = _Shape()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(content, "_NO_TEXT", _NO_TEXT)
        _scan(annotation, "", shape)
    return shape.text or any(
        issubclass(model, RootModel) or any(name == EXTRA for name, _, _ in _fields(model))
        for model, _ in shape.models
    )


def _text_under_a_kept_name(
    models: Iterable[tuple[str, str, type[BaseModel]]],
) -> dict[str, set[str]]:
    """The row entries of the top-level fields of `models`, each (op, the prefix of its
    side, model), that stand under a name the scrub keeps by classification and whose type
    can hold text, each with the ops that declare it. A field stands under each key the
    projection reads it under, its name and each alias (`event_args._field_keys`)."""
    kept = UNPLACED_ROW_KEYS | {"source_id"}
    found: dict[str, set[str]] = {}
    for op, prefix, model in models:
        for name, field in model.model_fields.items():
            keys = [key for key in event_args._field_keys(field, name) if key in kept]
            if keys and _holds_text(field.annotation):
                for key in keys:
                    found.setdefault(prefix + key, set()).add(op)
    return found


def _unread(declared: dict[str, set[str]]) -> list[str]:
    """Each field of `declared` whose entry the scrub leaves as written and that
    `_REVIEWED` does not hold for its op."""
    listed = set(memory_steps.ARGS_SCRUB_KEYS)
    return sorted(
        f"{entry} of {op}"
        for entry, ops in declared.items()
        if entry not in listed
        for op in ops - set(_REVIEWED.get(entry, ("", ""))[1].split())
    )


def test_every_kept_name_an_op_declares_as_text_is_rewritten_or_reviewed() -> None:
    """Fails when the input or the output model of an op declares, under the name of a
    count, a flag or a mode or under `source_id`, a top-level field whose type can hold
    text, unless the scrub rewrites its entry or `_REVIEWED` says what the entry holds and
    names the op; or when `_REVIEWED` holds an entry the scrub rewrites or an op that
    declares no such field. Whoever adds such a field gives it a closed type, adds its name
    to `steps_memory._ARGS_NAMED`, or reads what the op puts in it and names the op here."""

    class Word(RootModel[str]):
        pass

    class Open(BaseModel):
        model_config = ConfigDict(extra="allow")

    class MadeUp(BaseModel):
        top_k: str
        depth: list[str] | None = None
        limit: int | None = None
        mode: Literal["a", "b"] = "a"
        memory_key: str = ""
        # An id and the two models a row holds as text, under kept names.
        offset: UUID | None = None
        order: Word | None = None
        sections: Open | None = None
        # A name `_REVIEWED` holds for other ops on each side, and one the scrub rewrites.
        route: str = ""
        scope: str = ""
        # A field read under an alias that is a kept name, where its own name is none.
        shown: str = Field(default="", alias="fresh")

    made_up = _text_under_a_kept_name([("made.up", "", MadeUp), ("made.up", RESULT_PREFIX, MadeUp)])
    kept = ("top_k", "depth", "offset", "order", "sections", "route", "fresh")
    assert made_up.keys() == {p + n for n in (*kept, "scope") for p in ("", RESULT_PREFIX)}
    assert _unread(made_up) == sorted(
        f"{p}{n} of made.up" for n in kept for p in ("", RESULT_PREFIX)
    )
    declared = _text_under_a_kept_name(
        (op.name, prefix, model)
        for op in ALL_OPERATIONS
        for prefix, model in (("", op.input_model), (RESULT_PREFIX, op.output_model))
    )
    assert _unread(declared) == []
    assert sorted(_REVIEWED.keys() & set(memory_steps.ARGS_SCRUB_KEYS)) == []
    assert [
        f"{entry} of {op}"
        for entry, (_, ops) in _REVIEWED.items()
        for op in ops.split()
        if op not in declared.get(entry, set())
    ] == []


# One address as text, as a one-item list and as the key of a map.
_SHAPES: dict[str, Any] = {"text": _ADDRESS, "list": [_ADDRESS], "map": {_ADDRESS: 1}}


def test_a_row_holds_text_under_a_kept_name_only_where_the_census_lists_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the map of a call that sends an address under every name the scrub keeps
    by classification, as text, a one-item list or the key of a map, holds it under a name
    whose field the census above does not list for the op's input model, under
    `source_id`, or as a map under any name; when its entry under `consumer` is another
    than the tag the `consumer` column takes; or when an op has no reader, or one that
    cannot be built, for a field it declares under such a name. So a model under a kept
    name holds no text of a row, as the census reads it: a row copies no map there."""
    kept = sorted(UNPLACED_ROW_KEYS | {"source_id"})
    # One call holds every kept name.
    monkeypatch.setattr(event_args, "_MAX_ENTRIES", len(kept) + 8)
    held: dict[str, set[tuple[str, str]]] = {shape: set() for shape in _SHAPES}
    for op in ALL_OPERATIONS:
        model = op.input_model
        declared = (known_fields(model, include_forbidden=True) or frozenset()) & UNPLACED_ROW_KEYS
        # A reader that cannot be built would cut the map, and nothing below would see it.
        assert event_args._unplaced_fields(model).keys() == declared, op.name
        listed = _text_under_a_kept_name([(op.name, "", model)]).keys()
        for shape, value in _SHAPES.items():
            sent = dict.fromkeys(kept, value)
            args = project_args(sent, model)
            assert "source_id" not in args, (op.name, shape)
            assert args.get("consumer", "") == explicit_consumer(sent), (op.name, shape)
            names = {name for name in kept if _ADDRESS in args.get(name, "")} - {"consumer"}
            assert sorted(names - listed) == [], (op.name, shape)
            held[shape] |= {(name, op.name) for name in names}
    assert held["map"] == set()
    # The labels the census reviews stand where their op's field takes the text.
    assert {("build", "ui.vitals"), ("route", "ui.vitals")} <= held["text"]
    assert {name for name, _ in held["text"]} <= _REVIEWED.keys() | memory_steps._ARGS_NAMED
