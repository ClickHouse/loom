"""A person erasure's statements over the other read records, on real tables in
clickhouse-local: a run's reads with its begin row, its parent link and its markers, an
answer's record and labels, the search misses with the gap builds made from them, the
exposure rows and the searches' trace rows. The values it resolves the person's spellings
from, the delete, and the census that then counts nothing.

A defect these fail on: a row naming the person by an address that is no Loom account (the
person a trusted caller acted for, a bot's or an end-user token's end user, the subject
`user:<id>` of their end-user token, an unmapped chat id) left after the step, a run's row that names no namespace read left when its
request named one of the namespaces as its own, a spelling only these tables hold not
found, a row that also names a Loom user id taken, a row outside the namespaces taken, a
gap build of a namespace the person asked nothing in taken, or a census that counts a row
stamped after the second the erasure was recorded in.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.domain.person_hash import person_hash
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_ledgers
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import telemetry
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SP = ["unmapped:u0acme42", "fay@example.com"]
FAY = {
    "emails": [person_hash("acme", "email", "fay@example.com")],
    "slack_ids": [person_hash("acme", "slack_id", "U0ACME42")],
}
READS = ("run_reads", "answer_feedback", "search_misses", "memory_exposures", "search_trace_log")
# What `speaker_values` reads beside them, empty here.
OTHERS = (
    "read_receipts",
    "read_receipts_private",
    "citation_credits",
    "agent_events",
    "agent_events_private",
    "agent_spend_hourly",
)


def _values(cols: dict[str, str]) -> tuple[str, str]:
    values = ", ".join(v if v.startswith(("[", "now")) else f"'{v}'" for v in cols.values())
    return ", ".join(cols), values


def _run_read(key: str, namespace: str, subjects: str, kind: str = "read", **cols: str) -> str:
    """A run's row of `kind`, a read of `namespace` by default: `subjects` holds its
    principals lower-cased, as `run_reads.subjects_of` stamps them."""
    names, values = _values(
        {"org": "acme", "run_key": key, "kind": kind, "namespace": namespace, **cols}
    )
    return (
        f"INSERT INTO loom.run_reads ({names}, subjects, expires_at)"
        f" VALUES ({values}, {subjects}, now() + 86400)"
    )


def _feedback(run_id: str, kind: str, namespace: str, read: str, **cols: str) -> str:
    """An answer's record or label, asked in `namespace`, reading `read`."""
    names, values = _values(
        {"org": "acme", "namespace": namespace, "run_id": run_id, "kind": kind, **cols}
    )
    return (
        f"INSERT INTO loom.answer_feedback (answered_at, {names}, namespaces_read)"
        f" VALUES (now64(3), {values}, {read})"
    )


def _miss(miss_id: str, namespace: str, asker: str, user_id: str = "-") -> str:
    return (
        "INSERT INTO loom.search_misses (miss_id, org, namespace, user_id, asker, normalized)"
        f" VALUES ('{miss_id}', 'acme', '{namespace}', '{user_id}', '{asker}', 'q')"
    )


def _exposure(request: str, namespace: str, actor: str, user_id: str = "-") -> str:
    return (
        "INSERT INTO loom.memory_exposures (org, namespace, actor, user_id, operation,"
        f" request_id, returned_keys) VALUES ('acme', '{namespace}', '{actor}', '{user_id}',"
        f" 'memory.search', '{request}', ['k'])"
    )


def _trace(query: str, namespace: str, actor: str) -> str:
    """A search's trace row: its reader, the token's subject, as `kind:subject`."""
    return (
        "INSERT INTO loom.search_trace_log (org, namespace, agent, query, actor)"
        f" VALUES ('acme', '{namespace}', 'ag', '{query}', '{actor}')"
    )


def _gap(namespace: str) -> str:
    return (
        "INSERT INTO loom.knowledge_gaps (org, namespace, build, gap_id, head, samples,"
        f" askers, asks, last_at) VALUES ('acme', '{namespace}', 1, 'g', 'q', ['q'], 1, 1,"
        " now())"
    )


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    client = KeptCH(tmp_path, *(ddl(t) for t in (*READS, *OTHERS, "knowledge_gaps")))
    tc = "'tc'"
    client.create(
        # A trusted caller (`tc`) acting for Fay: the read runs as her address.
        _run_read("acted-for", "a", f"['fay@example.com', {tc}]", actor="fay@example.com"),
        # The trusted caller acting as itself for her chat id, and a bot naming her as its
        # end user.
        _run_read(
            "unmapped", "a", f"['unmapped:u0acme42', {tc}]", user_id="unmapped:U0ACME42", actor="tc"
        ),
        _run_read("bot", "a", "['fay@example.com', 'sa:bot']", user_id="Fay@Example.com"),
        _run_read("elsewhere", "b", "['fay@example.com']", actor="fay@example.com"),
        # A read that also names a Loom user: as its end user, as the person an item was
        # read as, or in its audience.
        _run_read("with-user", "a", "['fay@example.com', 'u-123']", user_id="u-123"),
        _run_read(
            "read-as-user",
            "a",
            "['fay@example.com', 'u-123']",
            actor="fay@example.com",
            reader_person="u-123",
        ),
        _run_read(
            "audience-user",
            "a",
            "['fay@example.com']",
            actor="fay@example.com",
            audience="user:dee@example.com",
        ),
        _run_read("other", "a", "['gil@example.com']", actor="gil@example.com"),
        # Fay's end-user token, whose subject is `user:<id>`, with the end user it names
        # and without one; another end user's token reading for her stays.
        _run_read(
            "end-user",
            "a",
            "['fay@example.com', 'user:fay@example.com']",
            user_id="fay@example.com",
            actor="user:fay@example.com",
        ),
        _run_read(
            "end-user-alone",
            "a",
            "['user:fay@example.com']",
            user_id="-",
            actor="user:Fay@example.com",
        ),
        _run_read(
            "other-end-user",
            "a",
            "['fay@example.com', 'user:gil@example.com']",
            user_id="fay@example.com",
            actor="user:gil@example.com",
        ),
        # The rows of a run that name no namespace read, written by requests that named
        # `a` as their own: the run's begin row, its link to the run it continues (whose
        # key the row holds as its namespace), and the marker of a lost read for her chat
        # id. The same begin row from a request in `b`, and a read of `b` from one in `a`,
        # are outside the erasure.
        _run_read(
            "begin-a",
            "",
            f"['fay@example.com', {tc}]",
            "begin",
            actor="fay@example.com",
            session_namespace="a",
        ),
        _run_read(
            "parent-a",
            "run:p1",
            f"['fay@example.com', {tc}]",
            "parent",
            actor="fay@example.com",
            session_namespace="a",
        ),
        _run_read(
            "marker-a",
            "",
            f"['unmapped:u0acme42', {tc}]",
            "incomplete",
            user_id="unmapped:U0ACME42",
            actor="tc",
            session_namespace="a",
        ),
        _run_read(
            "begin-b",
            "",
            "['fay@example.com']",
            "begin",
            actor="fay@example.com",
            session_namespace="b",
        ),
        _run_read(
            "read-b-from-a",
            "b",
            "['fay@example.com']",
            actor="fay@example.com",
            session_namespace="a",
        ),
        # Fay's answer and her label on it, the judge's verdict on it, an answer asked in
        # another namespace that read `a`, and an answer for her chat id.
        _feedback(
            "r1", "answer", "a", "['a']", user_id="fay@example.com", actor="human:fay@example.com"
        ),
        _feedback(
            "r1",
            "label",
            "a",
            "['a']",
            labeler="fay@example.com",
            user_id="fay@example.com",
            actor="human:fay@example.com",
        ),
        _feedback(
            "r1",
            "judge",
            "a",
            "['a']",
            labeler="judge:0f",
            user_id="fay@example.com",
            actor="process:loom",
        ),
        _feedback("r2", "answer", "home", "['home', 'a']", user_id="Fay@Example.com"),
        _feedback("r3", "answer", "a", "['a']", user_id="unmapped:U0ACME42", actor="process:tc"),
        # A Loom user's label on an answer for Fay, and Fay's answer in another namespace.
        _feedback(
            "r1",
            "label",
            "a",
            "['a']",
            labeler="u-ana",
            user_id="u-ana",
            actor="human:u-ana",
            audience="user:fay@example.com",
        ),
        _feedback("r4", "answer", "b", "['b']", user_id="fay@example.com"),
        # A miss names the person the token stands for, folded (`asker`), and only an
        # end-user token's end user as it names them (`user_id`): Fay acted for by a
        # trusted caller, and an end-user token for her. A trusted caller acting as itself
        # for an unmapped person is its own asker, with no end user.
        _miss("acted-for", "a", "fay@example.com"),
        _miss("end-user", "a", "fay@example.com", "FAY@EXAMPLE.COM"),
        _miss("elsewhere", "b", "fay@example.com"),
        _miss("other", "c", "gil@example.com"),
        *(_gap(ns) for ns in ("a", "b", "c")),
        _exposure("acted-for", "a", "fay@example.com"),
        _exposure("unmapped", "a", "tc", "unmapped:U0ACME42"),
        _exposure("bot", "a", "sa:bot", "FAY@example.com"),
        _exposure("with-user", "a", "fay@example.com", "u-123"),
        _exposure("elsewhere", "b", "fay@example.com"),
        _exposure("other", "a", "tc"),
        # Fay's end-user token, with and without the end user it names, and another end
        # user's token naming her.
        _exposure("end-user", "a", "user:fay@example.com", "fay@example.com"),
        _exposure("end-user-alone", "a", "user:FAY@example.com"),
        _exposure("other-end-user", "a", "user:gil@example.com", "fay@example.com"),
        # A search's reader: a trusted caller's service account acting for Fay, a person's
        # token acting for her in another case, and an end-user token for her. The trusted
        # caller acting as itself, a Loom user, Fay in `b` and another person stay.
        _trace("acted-for", "a", "process:fay@example.com"),
        _trace("human-for", "a", "human:fay@EXAMPLE.com"),
        _trace("end-user", "a", "human:user:FAY@example.com"),
        _trace("as-itself", "a", "process:tc"),
        _trace("user", "a", "human:u-123"),
        _trace("elsewhere", "b", "process:fay@example.com"),
        _trace("other", "a", "human:gil@example.com"),
    )
    return client


async def test_the_values_include_the_persons_of_the_read_records(ch: KeptCH) -> None:
    got = await steps_ledgers.speaker_values("acme", ["a", "c"], **FAY, ch=ch)  # type: ignore[arg-type]
    # The trusted caller, a bot, a Loom user id and another person's address are not read;
    # an answer asked elsewhere that read `a` is, and a trace row's reader without its kind.
    assert got == [
        "FAY@EXAMPLE.COM",
        "FAY@example.com",
        "Fay@Example.com",
        "fay@EXAMPLE.com",
        "fay@example.com",
        "unmapped:U0ACME42",
        "unmapped:u0acme42",
        "user:FAY@example.com",
        "user:fay@example.com",
    ]


async def test_the_step_takes_the_persons_read_records_of_its_namespaces_only(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    # KeptCH runs each mutation synchronously: nothing is left to wait for.
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)
    ns = ["a", "c"]
    before = await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch)  # type: ignore[arg-type]
    assert before == {
        "loom.run_reads": 8,
        "loom.answer_feedback": 5,
        "loom.search_misses": 2,
        "loom.memory_exposures": 5,
        "loom.search_trace_log": 3,
    }
    # The gap builds of `a`, where the person asked, and twenty-three rows.
    assert await steps_ledgers.delete_speaker_reads("acme", ns, SP, ch=ch) == 24  # type: ignore[arg-type]
    assert await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch) == {}  # type: ignore[arg-type]
    kept = {
        table: sorted(r["k"] for r in await ch.query_all(f"SELECT {key} AS k FROM loom.{table}"))
        for table, key in (
            ("run_reads", "run_key"),
            ("answer_feedback", "concat(run_id, '/', kind, '/', labeler)"),
            ("search_misses", "miss_id"),
            ("memory_exposures", "request_id"),
            ("search_trace_log", "query"),
            ("knowledge_gaps", "namespace"),
        )
    }
    assert kept == {
        "run_reads": [
            "audience-user",
            "begin-b",
            "elsewhere",
            "other",
            "other-end-user",
            "read-as-user",
            "read-b-from-a",
            "with-user",
        ],
        "answer_feedback": ["r1/label/u-ana", "r4/answer/"],
        "search_misses": ["elsewhere", "other"],
        "memory_exposures": ["elsewhere", "other", "other-end-user", "with-user"],
        "search_trace_log": ["as-itself", "elsewhere", "other", "user"],
        "knowledge_gaps": ["b", "c"],
    }


async def test_the_census_counts_read_records_stamped_up_to_the_recorded_second(
    tmp_path: Path,
) -> None:
    """A person still being served after the step adds read records: the census counts
    those stamped up to the second the erasure was recorded in, that second included, and
    none stamped later."""
    recorded = datetime.now(UTC).replace(microsecond=250000)
    client = KeptCH(tmp_path, *(ddl(t) for t in (*READS, *OTHERS)))
    for i, at in enumerate((recorded.replace(microsecond=900000), recorded + timedelta(seconds=1))):
        ms = f"'{at:%Y-%m-%d %H:%M:%S.%f}'"
        client.create(
            "INSERT INTO loom.run_reads (org, run_key, kind, namespace, actor, subjects,"
            f" first_read_at, expires_at) VALUES ('acme', 'r{i}', 'read', 'a',"
            f" 'fay@example.com', ['fay@example.com'], {ms}, now() + 86400)",
            "INSERT INTO loom.answer_feedback (answered_at, ts, org, namespace, run_id, kind,"
            f" user_id, namespaces_read) VALUES ({ms}, {ms}, 'acme', 'a', 'r{i}', 'answer',"
            " 'fay@example.com', ['a'])",
            "INSERT INTO loom.search_misses (ts, miss_id, org, namespace, asker, normalized)"
            f" VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'm{i}', 'acme', 'a', 'fay@example.com', 'q')",
            "INSERT INTO loom.memory_exposures (ts, org, namespace, actor, operation,"
            f" returned_keys) VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'acme', 'a', 'fay@example.com',"
            " 'memory.search', ['k'])",
            "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query, actor)"
            f" VALUES ('{at:%Y-%m-%d %H:%M:%S}', 'acme', 'a', 'ag', 'q{i}',"
            " 'process:fay@example.com')",
        )
    with erasure_mutations.recorded_scope(recorded):
        got = await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert got == {f"loom.{t}": 1 for t in READS}


async def test_a_trace_row_served_before_the_recorded_second_counts_when_it_lands_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a trace row takes its `ts` from its insert (`DEFAULT now()`): the row is
    written after the response, so one for a search served before the erasure was recorded
    could land after `speaker.receipts` ran, stamped past the recorded second, and the
    census would let the erasure complete with the query kept for the table's TTL. The row
    carries the time it was built, and it lands here after that second."""
    served = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0, tzinfo=None)
    monkeypatch.setattr(telemetry, "naive_utc_now", lambda: served)
    monkeypatch.setattr(telemetry, "_reader_actor", lambda: "process:fay@example.com")
    search = MemorySearchInput(org="acme", namespace="a", agent="ag", query="q")
    row = telemetry._build_trace_row(
        search, SimpleNamespace(results=[]), SimpleNamespace(model_name=""), 5
    )
    client = KeptCH(tmp_path, *(ddl(t) for t in (*READS, *OTHERS)))
    # The columns the census reads, as built (a row with no `ts` lands with the column's
    # default): the local insert infers each column's type from the row, and an empty map
    # cannot be inferred.
    census = ("ts", "org", "namespace", "agent", "query", "actor")
    landed = {k: row[k] for k in census if k in row}
    await client.insert("loom.search_trace_log", [landed])
    with erasure_mutations.recorded_scope(served.replace(tzinfo=UTC) + timedelta(seconds=1)):
        got = await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert got == {"loom.search_trace_log": 1}
    assert row["ts"] == served
