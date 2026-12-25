"""A content reply's namespaces are recorded as its run's reads before it leaves
(`server.memory.app.run_reads`): one waited insert, refused for a bot that can write
when it fails, a marker for a person's run instead."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable, NamespaceLabelFacts, ShadowSet
from server.core import ch, request_work
from server.core.errors import OverloadedError, RunLabelUnavailableError
from server.core.request_work import Served
from server.identity.app import account_admin
from server.memory.app import read_receipts, run_reads
from server.memory.domain.run_reads import READS_MAX
from server.observability import run_context
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
OP = SimpleNamespace(name="memory.search", row_scoped=False)


class _CH:
    """Records each insert with its settings and each read with the settings the client
    would send; fails what a test asks it to."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.params: list[tuple[str, Any]] = []
        self.fail_reads = self.fail_markers = False
        self.fail_records = False
        self.begin: list[dict[str, Any]] = []
        self.levels: dict[str, list[dict[str, Any]]] = {}
        self.marked: list[dict[str, Any]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        marker = all(r["kind"] in ("incomplete", "item_incomplete") for r in rows)
        if self.fail_markers if marker else self.fail_records:
            raise RuntimeError("replica down")
        self.inserts.append((table, rows, dict(settings or {})))

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, ch.statement_settings(sql, settings)))
        self.params.append((sql, params))
        if self.fail_reads:
            raise RuntimeError("replica down")
        if "kind = 'begin'" in sql:
            return self.begin
        if "DISTINCT run_key" in sql:
            return self.marked
        keys = params["keys"]
        return [r for k in keys for r in self.levels.get(k, [])]

    def rows(self) -> list[dict[str, Any]]:
        return [r for _, rows, _ in self.inserts for r in rows]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    yield from recording_store(monkeypatch)


def recording_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    """A recording store with the record's gates open, auth on and no run; the label
    state answers what FACTS, SUMMARY and SETS hold."""
    client = _CH()
    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads, "returns_content", lambda op: True)
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(run_reads, "identity", lambda input, p: run_reads.Ident(actor=p.subject))
    monkeypatch.setattr(run_reads, "_gate_was_open", False)
    run_reads._seen.clear()
    run_reads._families.clear()

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: FACTS.get(n, NamespaceLabelFacts()) for n in names}

    async def removal_holders(org: str, targets: Any) -> set[tuple[str, int]]:
        return {h for t in targets for h in SUMMARY.get(t, ())}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {s: tuple(ShadowSet(*x) for x in SETS.get(s, ())) for s in shadows}

    monkeypatch.setattr(run_reads.namespace_labels, "facts", facts)
    monkeypatch.setattr(run_reads.namespace_labels, "removal_holders", removal_holders)
    monkeypatch.setattr(run_reads.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(
        run_reads.metrics, "count_run_reads_label_fallback", lambda kind: FALLBACKS.append(kind)
    )
    FACTS.clear()
    SUMMARY.clear()
    SETS.clear()
    FALLBACKS.clear()
    yield client
    run_reads._seen.clear()
    run_reads._families.clear()


FACTS: dict[str, NamespaceLabelFacts] = {}
# Each target's removal summary, `(namespace, incarnation)` of each entry.
SUMMARY: dict[str, set[tuple[str, int]]] = {}
# Each shadow's label sets, `(label_set_id, entries)`.
SETS: dict[str, tuple[tuple[int, tuple[str, ...]], ...]] = {}
# The fallbacks a record counted, by kind.
FALLBACKS: list[str] = []


def _bot(*, read_only: bool = False, companion: str = "", roles: tuple[Role, ...] = ()) -> AuthInfo:
    return AuthInfo(
        subject="sa:helper",
        org=ORG,
        namespaces=("team",),
        roles=roles or (Role.WRITER,),
        is_service_account=True,
        token_id="jti-1",
        bot_flags=BotFlags(read_only=read_only, companion_writer=companion),
    )


def _person() -> AuthInfo:
    return AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
        token_id="jti-2",
    )


def _served(*names: str, unknown: bool = False) -> Served:
    return Served(set(names), unknown=unknown)


async def _record(auth: AuthInfo, served: Served, namespace: str | None = "team") -> None:
    await run_reads.record_reply(OP, auth, ORG, namespace, served, SimpleNamespace(org=ORG))  # type: ignore[arg-type]


def _refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(
        run_reads.metrics, "count_run_label_refusal", lambda *, reason: said.append(reason)
    )
    return said


async def test_one_waited_insert_records_a_reply_over_100_namespaces(store: _CH) -> None:
    await _record(_bot(), _served(*(f"ns{i}" for i in range(100))))
    assert len(store.inserts) == 1
    table, rows, sent = store.inserts[0]
    assert table == "loom.run_reads"
    assert sent == {"async_insert": 0, "insert_quorum": "auto", "insert_quorum_parallel": 0}
    assert {r["run_key"] for r in rows} == {"tok:jti-1::"}
    assert len(rows) == 100 and {r["kind"] for r in rows} == {"read"}
    assert all("sa:helper" in r["subjects"] and r["family"] == "sa:helper" for r in rows)


async def test_a_second_reply_over_the_same_namespaces_writes_nothing_and_a_new_audience_does(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(_bot(), _served("a", "b"))
    await _record(_bot(), _served("a", "b"))
    assert len(store.inserts) == 1
    bound = SimpleNamespace(audience=SimpleNamespace(wire=lambda: "group:eng"))
    monkeypatch.setattr(run_reads.reach, "current", lambda: bound)
    await _record(_bot(), _served("a"))
    assert len(store.inserts) == 2
    assert store.inserts[1][1][0]["audience"] == "group:eng"
    assert store.inserts[1][1][0]["run_key"] == "tok:jti-1::group:eng"


async def test_a_read_only_bot_without_a_companion_records_nothing_and_is_served(
    store: _CH,
) -> None:
    store.fail_records = store.fail_markers = True
    await _record(_bot(read_only=True), _served("a"))
    assert store.inserts == []


async def test_a_read_only_bot_with_a_companion_records(store: _CH) -> None:
    await _record(_bot(read_only=True, companion="writer"), _served("a"))
    assert [r["namespace"] for r in store.rows()] == ["a"]


async def test_a_writing_bot_whose_record_fails_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.status_code == 503 and refused.value.code == "BACKEND_UNAVAILABLE"
    assert refused.value.extra["reason"] == "run_label_unavailable"
    assert refused.value.extra["cause"] == "store_unavailable"
    assert said == ["store_unavailable"]
    assert run_reads._seen.get((ORG, "tok:jti-1::", "read", "a", 0, "")) is None


async def test_a_person_whose_record_fails_is_served_and_each_run_key_marked(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_records = True
    await _record(_person(), _served("a"))
    assert len(store.inserts) == 1
    _, rows, sent = store.inserts[0]
    assert sent == {"async_insert": 0}
    assert [(r["run_key"], r["kind"], r["namespace"]) for r in rows] == [
        ("run:s-1", "incomplete", "")
    ]
    assert rows[0]["subjects"] == ["ana@example.com"]


async def test_a_person_whose_marker_fails_too_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_records = store.fail_markers = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_person(), _served("a"))
    assert refused.value.extra["cause"] == "store"


async def test_reads_of_sends_the_markers_read_without_sequential_consistency(
    store: _CH,
) -> None:
    store.begin = [{"family": "ana@example.com", "first_read_at": datetime(2026, 1, 1)}]
    store.levels["run:r1"] = [
        {"run_key": "run:r1", "kind": "read", "namespace": "a", "incarnation": 2, "audience": ""}
    ]
    store.marked = [{"run_key": "run:r1", "kind": "incomplete"}]
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.entries == frozenset({"a#2"}) and got.recorded and got.incomplete
    sequential = {
        sql.split("WHERE")[0].split()[-1] + (" marker" if "DISTINCT" in sql else ""): sent.get(
            "select_sequential_consistency"
        )
        for sql, sent in store.reads
    }
    assert sequential["loom.run_reads marker"] in (None, 0)
    assert all(v == 1 for k, v in sequential.items() if not k.endswith("marker"))


async def test_a_marker_written_before_a_restart_reads_back_incomplete(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    store.fail_records = True
    await _record(_person(), _served("a"))
    marker = store.inserts[0][1][0]
    # A fresh process: nothing of the failed record is held in memory.
    run_reads._seen.clear()
    run_reads._families.clear()
    store.marked = [{"run_key": marker["run_key"], "kind": "incomplete"}]
    assert (await run_reads.reads_of(ORG, "run:s-1")).incomplete


async def test_with_the_gate_closed_nothing_is_written_or_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: False)
    store.fail_records = True
    await _record(_bot(), _served("a"))
    assert store.inserts == []


async def test_with_the_gate_lost_a_bot_gets_the_fleet_refusal_and_a_person_a_marker(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    monkeypatch.setattr(run_reads, "_gate_was_open", True)
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: False)
    with pytest.raises(OverloadedError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    assert said == []
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("a"))
    assert [r["kind"] for r in store.rows()] == ["incomplete"]


async def test_bots_create_waits_for_the_fleet_for_either_flag(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(client: Any, migration: int) -> bool:
        return False

    saved: list[Any] = []
    monkeypatch.setattr(machines, "fleet_at", behind)
    monkeypatch.setattr(machines, "save", lambda *a, **k: saved.append(a))
    _, public = machines.generate_key()
    for flags in ({"declares_derivation": True}, {"companion_writer": "writer"}):
        bot = account_admin.bot_from(
            name="reader",
            org=ORG,
            namespace_roles=["team=viewer"],
            public_key_pem=public.decode(),
            **flags,  # type: ignore[arg-type]
        )
        with pytest.raises(OverloadedError) as refused:
            await account_admin.create_bot(bot, by="test", replace=False)
        assert refused.value.extra["reason"] == "rollout_incomplete"
    assert saved == []


async def test_an_answer_whose_namespaces_are_unknown_refuses_a_bot(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a", unknown=True))
    assert refused.value.extra["cause"] == "served_unknown" and said == ["served_unknown"]


async def test_a_header_run_of_another_family_records_only_the_token_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.begin = [{"family": "sa:other", "first_read_at": datetime(2026, 1, 1)}]
    await _record(_bot(), _served("a"))
    assert {r["run_key"] for r in store.rows()} == {"tok:jti-1::"}


async def test_a_header_run_of_the_callers_family_records_under_it(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-x")
    store.begin = [{"family": "sa:helper", "first_read_at": datetime(2026, 1, 1)}]
    await _record(_bot(), _served("a"))
    assert {r["run_key"] for r in store.rows()} == {"run:r-x", "tok:jti-1::"}


async def test_an_unknown_header_run_is_no_run(store: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-unknown")
    await _record(_person(), _served("a"))
    assert store.inserts == []


async def test_the_callers_own_session_run_without_a_begin_row_writes_one_in_the_same_insert(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    await _record(_person(), _served("a"))
    assert len(store.inserts) == 1
    assert sorted((r["run_key"], r["kind"]) for r in store.rows()) == [
        ("run:s-1", "begin"),
        ("run:s-1", "read"),
    ]


async def test_receipts_off_and_private_work_still_record(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import request_work
    from server.core.diagnostics import private_work

    monkeypatch.setattr(settings, "read_receipts_enabled", False)

    @read_receipts.records_receipts()
    async def handler(input: Any) -> dict[str, Any]:
        with private_work():
            read_receipts.note_document("docs", "s3://acme/a.md", revision=1)
        read_receipts.note_memory("team", "k", version=1)
        return {}

    with request_work.collect_served() as served:
        await handler(SimpleNamespace(org=ORG))
    await _record(_bot(), served)
    assert sorted(r["namespace"] for r in store.rows()) == ["docs", "team"]


async def test_a_shadow_name_is_recorded_as_its_target(store: _CH) -> None:
    from server.core import naming

    await _record(_bot(), _served(naming.shadow_of("team")))
    assert [r["namespace"] for r in store.rows()] == ["team"]


async def test_label_state_unread_refuses_a_bot(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(run_reads.namespace_labels, "facts", unread)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _served("a"))
    assert refused.value.extra["cause"] == "label_state"


async def test_default_label_namespaces_are_recorded_with_their_incarnations(store: _CH) -> None:
    FACTS["a"] = NamespaceLabelFacts(incarnation=3, default_label=("restricted",))
    FACTS["restricted"] = NamespaceLabelFacts(incarnation=7)
    await _record(_bot(), _served("a"))
    assert sorted((r["namespace"], r["incarnation"]) for r in store.rows()) == [
        ("a", 3),
        ("restricted", 7),
    ]


async def test_the_gate_namespace_stands_in_when_the_handler_noted_none(store: _CH) -> None:
    await _record(_bot(), _served(), namespace="team")
    assert [r["namespace"] for r in store.rows()] == ["team"]
    store.inserts.clear()
    run_reads._seen.clear()
    await run_reads.record_reply(
        SimpleNamespace(name="memory.get_by_id", row_scoped=True),  # type: ignore[arg-type]
        _bot(),
        ORG,
        "team",
        _served(),
        SimpleNamespace(org=ORG),
    )
    assert store.inserts == []


async def test_an_answer_of_an_op_that_noted_nothing_is_read_for_its_items_namespaces(
    store: _CH,
) -> None:
    answer = {"results": [{"namespace": "a", "rows": [{"namespace": "b"}]}, {"namespace": ""}]}
    await run_reads.record_reply(
        SimpleNamespace(name="code.search", row_scoped=False),  # type: ignore[arg-type]
        _bot(),
        ORG,
        None,
        _served(),
        SimpleNamespace(org=ORG),
        answer,
    )
    assert sorted(r["namespace"] for r in store.rows()) == ["a", "b"]


def test_an_answer_too_large_to_read_counts_as_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 3)
    with pytest.raises(run_reads.AnswerTooLarge):
        run_reads.answer_namespaces([[{"namespace": "a"}], [{"namespace": "b"}]])


# --- the label columns of the rows served ------------------------------------------------


def _noted(*rows: tuple[str, int | None, list[str] | None], admitted: Any = None) -> Served:
    with request_work.collect_served() as served:
        request_work.note_admitted(admitted or {})
        for namespace, set_id, removed in rows:
            request_work.note_served_row(namespace, label_set_id=set_id, reach_removed=removed)
    return served


def _recorded(store: _CH) -> list[tuple[str, int]]:
    return sorted((r["namespace"], r["incarnation"]) for r in store.rows())


async def test_a_shadow_row_records_every_entry_of_its_set_a_person_entry_included(
    store: _CH,
) -> None:
    person = "user:ana@example.com/notes"
    SETS["team~derived"] = ((41, ("r1#2", person)),)
    await _record(_bot(), _noted(("team~derived", 41, [])))
    assert _recorded(store) == [("r1", 2), ("team", 0), (person, 0)]
    assert FALLBACKS == []


async def test_a_row_records_the_namespace_of_each_removal_it_carries(store: _CH) -> None:
    await _record(_bot(), _noted(("team", 0, ["e1#4:everyone", "k#0:default_label"])))
    assert _recorded(store) == [("e1", 4), ("k", 0), ("team", 0)]


async def test_a_set_this_process_has_not_seen_is_read_again_and_a_missing_one_refuses(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(
        run_reads.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append(s)
    )
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_bot(), _noted(("team~derived", 41, [])))
    assert refused.value.extra["cause"] == "label_state"
    assert dropped == ["team~derived"]


async def test_a_shadow_row_without_its_set_records_every_set_the_request_reads_there(
    store: _CH,
) -> None:
    SETS["team~derived"] = ((41, ("r1#0",)), (42, ("r2#0",)), (43, ("r3#0",)))
    served = _noted(("team~derived", None, None), admitted={"team~derived": (41, 42)})
    await _record(_bot(), served)
    assert _recorded(store) == [("r1", 0), ("r2", 0), ("team", 0)]
    assert FALLBACKS == ["shadow"]


async def test_a_target_row_without_its_removals_records_its_summary(store: _CH) -> None:
    SUMMARY["team"] = {("e1", 0), ("k", 3)}
    await _record(_bot(), _noted(("team", None, None)))
    assert _recorded(store) == [("e1", 0), ("k", 3), ("team", 0)]
    assert FALLBACKS == ["target"]
    store.inserts.clear()
    run_reads._seen.clear()
    FALLBACKS.clear()
    await _record(_bot(), _noted(("team", 0, [])))  # its columns read: no fallback
    assert _recorded(store) == [("team", 0)] and FALLBACKS == []


async def test_a_writer_identity_and_session_key_add_no_statement_to_a_chain_read(
    store: _CH,
) -> None:
    """The keys beside the run join its first level's statement: the chain read sends as
    many statements with them as without, and answers their item entries, each read time
    in naive UTC as the other rows' times are, and item markers, while their incomplete
    markers leave the run complete."""
    store.begin = [{"family": "ana@example.com", "first_read_at": datetime(2026, 1, 1)}]
    store.levels["run:r1"] = [
        {"run_key": "run:r1", "kind": "read", "namespace": "a", "incarnation": 0, "audience": ""}
    ]
    await run_reads.reads_of(ORG, "run:r1")
    alone = len(store.reads)
    store.reads.clear()
    store.params.clear()
    # Postgres answers an aware time, ClickHouse a naive one.
    read_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    store.levels["wid:tok:jti-2"] = [
        {
            "run_key": "wid:tok:jti-2",
            "kind": "item",
            "namespace": "acl-" + "ab" * 12,
            "incarnation": 0,
            "audience": "",
            "item": "https://docs.example.com/plan",
            "reader_person": "ana@example.com",
            "delegator": "",
            "last_at": read_at,
        }
    ]
    store.marked = [
        {"run_key": "wid:tok:jti-2", "kind": "item_incomplete"},
        {"run_key": "run:s-1", "kind": "incomplete"},
    ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1", "wid:tok:jti-2", ""))
    assert len(store.reads) == alone == 3
    assert got.chain == ("run:r1",)
    (item,) = got.items
    assert (item.item.source_uri, item.key, item.read_at) == (
        "https://docs.example.com/plan",
        "wid:tok:jti-2",
        datetime(2026, 1, 2, 3, 4, 5),
    )
    assert got.items_incomplete and not got.incomplete
    # Both reads bind the start of the writer identity window.
    level, marker = (p for sql, p in store.params if "DISTINCT" in sql or "GROUP BY" in sql)
    assert level["since"] == marker["since"]
    store.marked.append({"run_key": "run:r1", "kind": "incomplete"})
    assert (await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))).incomplete


def _parent(key: str, parent: str) -> dict[str, Any]:
    return {"run_key": key, "kind": "parent", "namespace": parent, "incarnation": 0, "audience": ""}


@pytest.mark.parametrize(
    ("levels", "chain"),
    [
        ({"run:r2": "run:s-1"}, ("run:r2", "run:s-1")),
        ({"run:r2": "run:r1", "run:r1": "run:s-1"}, ("run:r2", "run:r1", "run:s-1")),
    ],
)
async def test_a_run_that_continues_the_session_run_is_held_by_its_incomplete_marker(
    store: _CH, levels: dict[str, str], chain: tuple[str, ...]
) -> None:
    """A `parent` row that names the MCP session's run, at any depth, makes it a run of
    the chain, read once with the first level: its incomplete marker marks the run, as it
    does without the session run among the extra keys."""
    for key, parent in levels.items():
        store.levels[key] = [_parent(key, parent)]
    store.marked = [{"run_key": "run:s-1", "kind": "incomplete"}]
    got = await run_reads.reads_of(ORG, "run:r2", extra_keys=("run:s-1", "wid:tok:jti-2"))
    assert got.chain == chain and got.incomplete
    # The begin row, one statement a level read, and the markers.
    assert len(store.reads) == len(levels) + 2
    marker_keys = next(p["keys"] for sql, p in store.params if "DISTINCT" in sql)
    assert marker_keys == [*chain, "wid:tok:jti-2"]


async def test_a_session_runs_reads_join_the_entries_but_record_only_as_a_run_of_the_chain(
    store: _CH,
) -> None:
    """The MCP session's run, read beside the run, adds its namespaces to the entries but
    leaves the run unrecorded; a run whose chain continues the session run is recorded by
    its reads."""
    store.levels["run:s-1"] = [
        {"run_key": "run:s-1", "kind": "read", "namespace": "a", "incarnation": 0, "audience": ""}
    ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.entries == frozenset({"a#0"}) and not got.recorded
    store.levels["run:r1"] = [_parent("run:r1", "run:s-1")]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.entries == frozenset({"a#0"}) and got.recorded


async def test_each_mirror_read_is_answered_with_the_run_that_read_it(store: _CH) -> None:
    """A read row of a mirror, the session run's included, is kept with its run key, so a
    write tells a run that read a mirror without recording an item of it; a read row of
    any other namespace is not."""
    mirror = "acl-" + "ab" * 12
    for key, names in (("run:r1", (mirror, "team")), ("run:s-1", (mirror,))):
        store.levels[key] = [
            {"run_key": key, "kind": "read", "namespace": ns, "incarnation": 0, "audience": ""}
            for ns in names
        ]
    got = await run_reads.reads_of(ORG, "run:r1", extra_keys=("run:s-1",))
    assert got.mirror_reads == frozenset({("run:r1", mirror), ("run:s-1", mirror)})


def _level_rows(kind: str, n: int) -> list[dict[str, Any]]:
    return [
        {
            "run_key": "run:r1",
            "kind": kind,
            "namespace": f"ns{i}",
            "incarnation": 0,
            "audience": "",
            "item": f"https://docs.example.com/{i}" if kind == "item" else "",
            "reader_person": "",
            "delegator": "",
            "last_at": datetime(2026, 1, 2),
        }
        for i in range(n)
    ]


async def test_item_entries_and_namespace_rows_are_bounded_apart(store: _CH) -> None:
    """Item entries past the bound mark the items truncated and leave the namespaces whole,
    so a write's label is not refused for item reads; namespace rows past it mark the
    record truncated."""
    store.levels["run:r1"] = _level_rows("item", READS_MAX + 1) + _level_rows("read", 1)
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.items_truncated and not got.truncated
    assert len(got.items) == READS_MAX and got.entries == frozenset({"ns0#0"})
    store.levels["run:r1"] = _level_rows("read", READS_MAX + 1) + _level_rows("item", 1)
    got = await run_reads.reads_of(ORG, "run:r1")
    assert got.truncated and not got.items_truncated and len(got.items) == 1
