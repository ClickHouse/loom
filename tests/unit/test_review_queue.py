"""decision.review_queue (`server.memory.app.review_queue`) and its page statements
(`server.memory.store.review_queue`). These tests fail when a page statement reads wide
columns, aliases `memory_id`, filters the window on another time, or lets an edge with a
privacy cause through; when a cursor replays under other filters, or a page reads
another position than its cursor names; when the keyed reads of a page are not one
round, the review records after the heads, before the turns; when a decision the review
records read confirmed, a head gone or rejected, a page edge gone, or a key pending its
privacy purge is listed, or a record of a derived-shadow row's version the caller does
not read decides anything; when
`older_total` costs a statement on any page but an empty first one with a window; when
the marked_wrong view takes a waiting filter or reads edges before it knows which marks
stand; or when a failed read of the records or heads is served as a list, or a failed
read of the facts or roles serves actions.

Row-level SQL behaviour is tests/integration/test_review_queue.py's and
tests/unit/test_review_queue_sql.py's: these fakes and the analyzer do not evaluate it, except
the marked view's page statement over a ClickHouse copy behind its Postgres heads, which runs
on clickhouse-local."""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.core import label_scope, naming, pg
from server.core.cursor_envelope import filters_digest
from server.core.cursors import encode_bound_cursor
from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    OverloadedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import (
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
)
from server.memory.app import decision_trust
from server.memory.app import review_queue as rq
from server.memory.app.decision_trust import CallerIds
from server.memory.domain.lineage import EXTRACTOR_AGENT, CheckFlag, LineageEdge, MemoryKey, Quote
from server.memory.domain.redaction_lineage import Version
from server.memory.domain.review_state import DEFAULT_KINDS, MINED_ORIGINS, ReviewRecord
from server.memory.store import MemoryRow
from server.memory.store import decision_reviews as records_store
from server.memory.store import reads as memory_reads
from server.memory.store import review_queue as store
from server.memory.store.records import DecisionRecord
from server.memory.store.sql import SHARED_ROW_SQL
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_memory_verify import _token

NS = "ns"
ANA = "ana@acme.com"
CY = "cy@acme.com"
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
TEXT = "Ben: We ship the export on Friday.\n\nAna Ruiz: The customer demo is on Monday.\n"


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _row(n: int, **over: Any) -> MemoryRow:
    value = f"Decided Ship item {n} on Friday."
    base: dict[str, Any] = {
        "memory_id": _id(n),
        "org": "o",
        "namespace": NS,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": f"decision:{n}",
        "memory_type": "decision",
        "value": value,
        "confidence": 0.5,
        "version": 100 + n,
        "pinned": False,
        "created_at": NOW - timedelta(days=40),
        "expires_at": None,
        "actor": "process:cli:decisions",
        "content_sha256": served_content_sha256(value),
        "source_resource_id": f"knowledge:{NS}/zoom://m{n}#Weekly",
    }
    base.update(over)
    return MemoryRow(**base)


def _quote(text: str = "Ben: We ship the export on Friday.", **over: Any) -> Quote:
    base: dict[str, Any] = {
        "text": text,
        "turn_id": 1,
        "speaker": "Ben",
        "offset_start_ms": 754_000,
        "offset_end_ms": 758_000,
        "said_at": NOW - timedelta(days=1),
        "permalink": "",
        "recording_file": 1,
        "char_start": 0,
        "char_end": len(text),
    }
    base.update(over)
    return Quote(**base)


def _edge(row: MemoryRow, **over: Any) -> LineageEdge:
    n = int(row.memory_key.rsplit(":", 1)[1])
    base: dict[str, Any] = {
        "org": "o",
        "key": _key(row),
        "doc_namespace": NS,
        "source_uri": f"zoom://m{n}",
        "memory_id": str(row.memory_id),
        "section": "Weekly",
        "doc_revision": 2,
        "origin": "meeting",
        "item_type": "meeting_transcript",
        "item_time": NOW - timedelta(days=n),
        "quotes": (_quote(),),
        "outcome_quote_sha256": "",
        "check_flags": (),
        "state": "live",
        "cause": "",
        "kept_by": "",
        "pass_id": "p",
    }
    base.update(over)
    return LineageEdge(**base)


def _key(row: MemoryRow) -> MemoryKey:
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def _facts(uri: str, *emails: str, **over: Any) -> ItemFacts:
    base: dict[str, Any] = {
        "source_uri": uri,
        "revision": 2,
        "title": "Weekly planning",
        "topic": "Export launch",
        "item_time": None,
        "source_name": "zoom",
        "source_link": "",
        "recording_link": "https://zoom.us/rec/share/x",
        "participant_emails": frozenset(emails),
        "recording_files": 1,
    }
    base.update(over)
    return ItemFacts(**base)


def _record(mid: str, action: str, actor: str, sec: float, sha: str, **over: Any) -> ReviewRecord:
    return ReviewRecord(
        review_id=over.pop("review_id", f"r-{mid[-3:]}-{sec}"),
        memory_id=mid,
        action=action,
        via="decision.review",
        actor=actor,
        at=NOW - timedelta(hours=1) + timedelta(seconds=sec),
        participant=False,
        sha256_before=sha,
        sha256_after=sha,
        fields=(),
        **over,
    )


class _Queue:
    """The namespace's queue in memory: the page statements answer `keys` and `marks`;
    the keyed reads answer the heads, edges, records, decision records, item facts, turn
    maps and texts; each read's call is logged in `calls`, in order, and in `events` its
    start and, after a turn of the event loop, its end."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fleet = True
        self.keys: list[store.QueueKey] = []
        self.marks: list[store.MarkedKey] = []
        self.heads: dict[str, MemoryRow] = {}
        self.edges: dict[MemoryKey, list[LineageEdge]] = {}
        self.records: list[ReviewRecord] = []
        # review id -> the version of its derived-shadow row a record was made on, one the
        # caller reads no history of: `records_of` keeps it only where `apart` was served it
        self.made_on: dict[str, int] = {}
        self.apart: list[list[records_store.Apart]] = []  # the `apart` each records read sent
        self.over_cap: set[str] = set()
        self.decisions: list[DecisionRecord] = []
        self.proposals: dict[MemoryKey, list[str]] = {}  # key -> its stored proposals' ids
        self.facts: dict[tuple[str, str], ItemFacts] = {}
        self.maps: dict[tuple[str, str, int], TurnMap] = {}
        self.texts: dict[tuple[str, str, int], str] = {}
        self.readable: set[str] = {NS}  # namespaces the caller reads
        self.writer: bool | None = False
        self.admin: bool | None = False
        self.aliases: list[str] = [ANA]
        self.person_keys: tuple[str, ...] = ()  # the person keys of the caller's spellings
        self.people_tags: list[Any] = []  # the people tags each page statement was sent
        self.person_keys_sent: list[Any] = []  # the person keys each page statement was sent
        self.fail: dict[str, Exception] = {}  # read name -> what it raises
        self.fail_facts: set[str] = set()  # namespaces whose item facts read raises
        self.calls: list[str] = []
        self.events: list[str] = []
        self.round: set[str] = set()  # reads that each wait for the others to start
        self.queue_calls: list[tuple[store.QueueFilters, Any, int]] = []
        self.proposals: dict[str, list[Any]] = {}  # memory_key -> its pending proposals
        # key -> the records stated again, each with the memory versions that held its words
        self.returned: dict[MemoryKey, dict[str, tuple[int, ...]]] = {}
        # (agent, user_id, session_id, memory_key) -> the key's memory versions
        self.versions: dict[tuple[str, str, str, str], list[Version]] = {}
        q = self

        def raising(name: str) -> None:
            q.calls.append(name)
            q.events.append(f"start {name}")
            if name in q.fail:
                raise q.fail[name]

        async def done(name: str) -> None:
            # A read of `round` ends once every read of it started, waiting a bounded number
            # of loop turns: reads made one after another never all start.
            for _ in range(20):
                if q.round <= {e.removeprefix("start ") for e in q.events}:
                    break
                await asyncio.sleep(0)
            q.events.append(f"end {name}")

        async def fleet() -> bool:
            return q.fleet

        async def queue_keys(
            org: str, ns: str, f: Any, *, aliases: Any, after: Any, limit: int, **kw: Any
        ):
            raising("queue_keys")
            q.queue_calls.append((f, after, limit))
            q.people_tags.append(kw.get("people_tags"))
            q.person_keys_sent.append(kw.get("person_keys"))
            rows = [
                k
                for k in q.keys
                if (f.since is None or k.item_time >= f.since)
                and (not f.participant_mine or k.caller_item)
                and f.has_check_flags in (None, k.has_flags)
                and set(k.kinds) & set(f.kinds)
            ]
            rows.sort(key=lambda k: (-k.item_time.timestamp(), k.memory_key, k.memory_id))
            total, mine = len(rows), sum(k.caller_item for k in rows)
            if after is not None:
                rows = [
                    k
                    for k in rows
                    if k.item_time < after[0]
                    or (k.item_time == after[0] and (k.memory_key, k.memory_id) > after[1:])
                ]
            page = rows[: limit + 1]
            return store.KeyPage(page, total if page else 0, mine if page else 0)

        async def marked_keys(org: str, ns: str, *, memory_key: str, after: Any, limit: int):
            raising("marked_keys")
            rows = sorted(q.marks, key=lambda m: (-m.marked_at.timestamp(), m.memory_id))
            if after is not None:
                rows = [
                    m
                    for m in rows
                    if m.marked_at < after[0]
                    or (m.marked_at == after[0] and m.memory_id > after[1])
                ]
            page = rows[: limit + 1]
            return store.MarkedPage(page, len(q.marks) if page else 0)

        async def heads_by_ids(org: str, ns: str, ids: Sequence[str], **kw: Any):
            raising("heads")
            await done("heads")
            return {i: q.heads[i] for i in ids if i in q.heads}

        async def records_of(
            org: str, pairs: Any, *, apart: Sequence[records_store.Apart] = (), **kw: Any
        ) -> records_store.RecordsRead:
            raising("records")
            await done("records")
            q.apart.append(list(apart))
            ids = {m for _ns, m in pairs}
            served = {a.memory_id: a.served for a in apart}
            by_id: dict[str, list[ReviewRecord]] = {}
            for r in q.records:
                if r.memory_id in served and q.made_on.get(r.review_id, -1) not in (
                    -1,
                    served[r.memory_id],
                ):
                    continue
                if r.memory_id in ids and r.memory_id not in q.over_cap:
                    by_id.setdefault(r.memory_id, []).append(r)
            return records_store.RecordsRead(by_id, frozenset(q.over_cap & ids))

        async def edges_of_decisions(org: str, keys: Sequence[MemoryKey], **kw: Any):
            raising("edges")
            await done("edges")
            return {k: q.edges[k] for k in keys if k in q.edges}

        async def active_decision_records(org: str, ns: str, keys: list[str], **kw: Any):
            raising("decision_records")
            await done("decision_records")
            return [d for d in q.decisions if d.memory_key in keys]

        async def ids_of(org: str, ns: str, keys: Sequence[str], **kw: Any):
            raising("proposals")
            return {
                key: frozenset(ids)
                for key, ids in q.proposals.items()
                if key[0] == ns and key[4] in keys
            }

        async def viewer_reach(org: str, ns: str, role: Any) -> bool | None:
            raising(f"reads {ns}")
            return ns in q.readable

        async def writer_reach(org: str, ns: str, role: Any) -> bool | None:
            raising("writer")
            await done("writer")
            return q.admin if role == Role.ADMIN else q.writer

        async def item_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, ItemFacts]:
            raising(f"facts {ns}")
            if ns in q.fail_facts:
                raise RuntimeError("item facts unread")
            await done(f"facts {ns}")
            return {u: f for (n, u), f in q.facts.items() if n == ns and u in uris}

        async def turn_maps(org: str, ns: str, pairs: Sequence[tuple[str, int]]):
            raising(f"turn_maps {ns}")
            await done(f"turn_maps {ns}")
            return {(u, r): q.maps[(ns, u, r)] for u, r in pairs if (ns, u, r) in q.maps}

        async def turn_texts(org: str, ns: str, pairs: Sequence[tuple[str, int]]):
            raising(f"turn_texts {ns}")
            await done(f"turn_texts {ns}")
            return {(u, r): q.texts[(ns, u, r)] for u, r in pairs if (ns, u, r) in q.texts}

        async def caller_ids(org: str, actor: str) -> CallerIds:
            raising("ids")
            keys = q.person_keys if actor == f"human:{ANA}" else ()
            return CallerIds(tuple(q.aliases), frozenset(keys))

        async def pending_of(org: str, ns: str, keys: Sequence[str], **kw: Any):
            return {k: list(q.proposals[k]) for k in keys if k in q.proposals}

        async def returned_of(org: str, keys: Sequence[MemoryKey], **kw: Any):
            return {k: dict(q.returned[k]) for k in keys if k in q.returned}

        async def writer_versions(org: str, ns: str, writers: Any, **kw: Any):
            raising("versions")
            return {w: list(q.versions[w]) for w in writers if w in q.versions}

        monkeypatch.setattr(rq, "review_fleet_ready", fleet)
        monkeypatch.setattr(rq.store, "queue_keys", queue_keys)
        monkeypatch.setattr(rq.store, "marked_keys", marked_keys)
        monkeypatch.setattr(rq, "heads_by_ids", heads_by_ids)
        monkeypatch.setattr(rq.decision_reviews, "records_of", records_of)
        monkeypatch.setattr(rq.decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(rq, "active_decision_records", active_decision_records)
        monkeypatch.setattr(decision_trust.decision_proposals, "ids_of", ids_of)
        monkeypatch.setattr(decision_trust, "row_reach", viewer_reach)
        monkeypatch.setattr(rq, "row_reach", writer_reach)
        monkeypatch.setattr(discussion_reads, "item_facts", item_facts)
        monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
        monkeypatch.setattr(discussion_reads, "turn_texts", turn_texts)
        monkeypatch.setattr(rq, "caller_ids", caller_ids)
        monkeypatch.setattr(rq.decision_proposals, "pending_of", pending_of)
        monkeypatch.setattr(rq.decision_rederivations, "returned_of", returned_of)
        monkeypatch.setattr(rq, "writer_versions", writer_versions)
        monkeypatch.setattr(rq, "utc_now", lambda: NOW)

        # The use-guidance reads of a page's rows: no code link, no tracked source, no
        # event.
        async def states(org: str, heads: Sequence[Any]) -> list[str]:
            raising("guidance")
            return ["not_applicable"] * len(heads)

        async def event_flags(org: str, heads: Sequence[Any], *, timeout_s: float) -> list[None]:
            return [None] * len(heads)

        monkeypatch.setattr(decision_trust, "guidance_code_states", states)
        monkeypatch.setattr(decision_trust, "guidance_source_states", states)
        monkeypatch.setattr(decision_trust, "guidance_event_flags", event_flags)

    def add(self, n: int, *, caller_item: bool = False, **edge: Any) -> MemoryRow:
        """A waiting meeting decision n days old: its head, live edge, page row and
        facts."""
        row = _row(n)
        e = _edge(row, **edge)
        self.heads[str(row.memory_id)] = row
        self.edges.setdefault(_key(row), []).append(e)
        assert e.item_time is not None
        self.keys.append(
            store.QueueKey(
                memory_key=row.memory_key,
                memory_id=str(row.memory_id),
                doc_namespace=e.doc_namespace,
                source_uri=e.source_uri,
                origin=e.origin,
                item_time=e.item_time,
                has_flags=bool(e.check_flags),
                caller_item=caller_item,
                kinds=("unconfirmed",),
                agent=EXTRACTOR_AGENT,
            )
        )
        emails = (ANA,) if caller_item else ()
        self.facts[(e.doc_namespace, e.source_uri)] = _facts(e.source_uri, *emails)
        return row


def queued(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    """A `_Queue` read by Ana, a person, with a note list of its own."""
    set_current_auth(_token(ANA))
    with degradations.scoped():
        yield _Queue(monkeypatch)
    set_current_auth(None)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    yield from queued(monkeypatch)


async def _list(**kw: Any) -> DecisionReviewQueueOutput:
    return await rq.handle_decision_review_queue(
        DecisionReviewQueueInput(org="o", namespace=NS, **kw)
    )


def _ids(out: DecisionReviewQueueOutput) -> list[str]:
    return [r.memory_id for r in out.rows]


def _filters(**over: Any) -> store.QueueFilters:
    base: dict[str, Any] = {
        "origins": ("meeting", "chat"),
        "since": None,
        "kinds": ("unconfirmed",),
        "source": "",
        "source_uri": "",
        "memory_key": "",
        "has_check_flags": None,
        "needs_evidence": False,
        "participant_mine": False,
    }
    base.update(over)
    return store.QueueFilters(**base)


# The namespace condition the page's caller takes from label_scope.
_NAMES = "(namespace = {ls_t0:String})"
# The names alone, which the review records are read under.
_KEY_NAMES = "namespace IN {lk_n:Array(String)}"


def _cte(sql: str, name: str, following: str) -> str:
    return sql[sql.index(f"{name} AS (") : sql.index(f"{following} AS (")]


# ---- S-Q1 and S-Q2 ----


def test_the_page_statement_reads_decision_rows_under_the_label_condition() -> None:
    """The decision rows take the namespace condition after FINAL."""
    m = _cte(store.queue_keys_sql(_filters(), _NAMES, _KEY_NAMES, after=False), "m", "mine")
    assert "FROM loom.memory FINAL" in m and _NAMES in m


def test_every_read_of_decision_rows_takes_the_shared_version_alone() -> None:
    """Fails when a part of S-Q1 or S-Q2 that reads `loom.memory` lets in a person's kept
    version, which keeps the decision's id beside the shared one in the derived shadow: the
    queue would list it, show its person's text and judge its records."""
    kinds = ("unconfirmed", "returned", "owner_inactive", "owner_unadmitted")
    sql = store.queue_keys_sql(_filters(kinds=kinds), _NAMES, _KEY_NAMES, after=False)
    # m, the returned, owner_inactive and owner_unadmitted arms, and xm; the owner_inactive
    # arm reads no row of the derived shadow, where every kept version is stored.
    assert sql.count("FROM loom.memory FINAL") == 5
    assert sql.count(SHARED_ROW_SQL) == 4
    assert sql.count(f"NOT {naming.shadow_name_sql('namespace')}") == 1
    for mirrored in (False, True):
        marked = store.marked_keys_sql(
            _NAMES, _KEY_NAMES, memory_key=False, after=False, mirrored=mirrored
        )
        assert marked.count("FROM loom.memory FINAL") == marked.count(SHARED_ROW_SQL) == 1


def test_the_page_statement_reads_narrow_rows_one_per_decision() -> None:
    sql = store.queue_keys_sql(_filters(), _NAMES, _KEY_NAMES, after=False)
    assert sql.count("LIMIT 1 BY memory_key") == 1
    assert len(re.findall(r"\bFROM e\b", sql)) == 1
    assert "FROM n" in _cte(sql, "m", "mine") and "FROM n" in _cte(sql, "mine", "k")
    mine = _cte(sql, "mine", "k")
    assert "source_uri IN (SELECT source_uri FROM n" in mine
    # The unconfirmed kind alone reads none of the other kinds' tables: of the proposals,
    # only the key columns that tell a proposal's edge from the decision's own.
    for table in ("decision_proposals FINAL", "memory_records", "xe AS ("):
        assert table not in sql, table
    assert "proposal_id FROM loom.decision_proposals WHERE" in _cte(sql, "e", "m")
    outer = sql[sql.rindex("SELECT memory_key, mid") :]
    for wide in ("value", "quotes", "check_flags"):
        assert wide not in outer, wide
    assert "ifNull(e.item_time, m.row_time) >= {since:DateTime64(3, 'UTC')}" in sql
    assert "changed_at" not in sql
    assert "AS memory_id" not in sql and "m.mid AS mid" in sql
    for name, following in (("n", "e"), ("e", "m")):
        assert "cause NOT IN {privacy:Array(String)}" in _cte(sql, name, following)
    assert "QUALIFY 1\n" in sql  # no cursor condition on a first page
    assert "count() OVER () AS total" in outer
    assert "countIf(caller_item) OVER () AS participant_items" in outer
    assert sql.endswith(
        "\nSETTINGS ignore_data_skipping_indices = 'memory_key_ngram', join_use_nulls = 0"
    )


def test_the_page_statement_groups_every_kind_by_decision() -> None:
    """Each kind of the default view is one arm of `x`, read with no FINAL-free shortcut,
    and each decision is one row naming its kinds in their order."""
    f = _filters(kinds=("proposed_revision", "unconfirmed", "people_lead"))
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False)
    x = _cte(sql, "x", "xe")
    assert "FROM loom.decision_proposals FINAL" in x and "state = 'pending'" in x
    assert "FROM loom.memory_records FINAL" in x and "owner_basis" in x
    assert "value_string IN ('field', 'asserted')" in x and "owner_inactive" not in x
    xk = _cte(sql, "xk", "u")
    assert "LEFT JOIN xe" in xk and "'recorded'" in xk
    g = sql[sql.index("g AS (") :]
    assert "GROUP BY mid, memory_key, agent" in g and "groupUniqArray(kind)" in g
    assert "source_uri IN (SELECT source_uri FROM n" in _cte(sql, "mine", "k")
    assert "UNION ALL SELECT source_uri FROM xe" in _cte(sql, "mine", "k")
    owner = store.queue_keys_sql(
        _filters(kinds=("owner_inactive",)), _NAMES, _KEY_NAMES, after=False
    )
    assert "hasAny(tags, {owner_tags:Array(String)})" in owner and "n AS (" not in owner
    assert "/*owned*/" not in owner
    # The departed owners' tags are bound by the statement; none binds an empty list,
    # which matches no decision.
    bound: dict[str, object] = {}
    store.queue_keys_sql(
        _filters(kinds=("owner_inactive",)),
        _NAMES,
        _KEY_NAMES,
        after=False,
        params=bound,
        owner_tags=["decision:owner:k1"],
    )
    assert bound["owner_tags"] == ["decision:owner:k1"]
    none: dict[str, object] = {}
    store.queue_keys_sql(
        _filters(kinds=("owner_inactive",)),
        _NAMES,
        _KEY_NAMES,
        after=False,
        params=none,
    )
    assert none["owner_tags"] == []
    assert "owner_tags" not in store.queue_keys_params(
        "o", NS, _filters(kinds=("owner_inactive",)), aliases=(), caller="", after=None, limit=1
    )


def test_the_owner_inactive_arm_takes_no_high_decision() -> None:
    """The `owner_inactive` arm feeds the page and its `total`, and takes the decisions
    the worklist entry counts. Fails when the arm keeps a decision whose sensitivity is
    `high`, or when the `owner_unadmitted` arm, which names its decisions by id, reads
    the sensitivity."""
    sql = store.queue_keys_sql(
        _filters(kinds=("owner_inactive", "owner_unadmitted")),
        _NAMES,
        _KEY_NAMES,
        after=False,
        params={},
        owner_tags=["decision:owner:k1"],
    )
    inactive, unadmitted = _cte(sql, "x", "xe").split("UNION ALL")
    assert "hasAny(tags, {owner_tags:Array(String)})" in inactive
    assert "sensitivity != 'high'" in inactive
    assert "sensitivity" not in unadmitted
    assert sql.count("sensitivity != 'high'") == 1


def test_the_page_parameters_bind_the_privacy_causes_and_the_window() -> None:
    p = store.queue_keys_params("o", NS, _filters(), aliases=(), caller="", after=None, limit=20)
    assert p["privacy"] == list(PRIVACY_CAUSES)
    assert (p["all"], p["aliases"], p["limit_plus_one"]) == (1, [""], 21)
    assert p["shadow"] == naming.shadow_of(NS)
    since = NOW - timedelta(days=30)
    p = store.queue_keys_params(
        "o", NS, _filters(since=since), aliases=(ANA,), caller="", after=None, limit=1
    )
    assert (p["all"], p["since"], p["aliases"]) == (0, since, [ANA])


@pytest.mark.parametrize(
    ("over", "fragment", "times"),
    [
        ({"source_uri": "zoom://m1"}, "source_uri = {source_uri:String}", 2),
        ({"memory_key": "decision:1"}, "memory_key = {memory_key:String}", 3),
        ({"has_check_flags": True}, "AND has_flags", 1),
        ({"has_check_flags": False}, "AND NOT has_flags", 1),
        ({"needs_evidence": True}, "max((row_namespace, mid) IN (", 1),
        # The records counted, and the shadow's records whose versions they are read at.
        ({"needs_evidence": True}, "action = 'needs_evidence'", 3),
        ({"needs_evidence": True}, "AND evidence", 1),
        ({"participant_mine": True}, "AND caller_item", 1),
        ({"source": "zoom"}, "source_name = {source:String}", 1),
    ],
)
def test_each_filter_binds_its_condition(over: dict[str, Any], fragment: str, times: int) -> None:
    f = _filters(**over)
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False)
    assert sql.count(fragment) == times, sql
    assert fragment not in store.queue_keys_sql(_filters(), _NAMES, _KEY_NAMES, after=False)
    params = store.queue_keys_params("o", NS, f, aliases=(), caller="", after=None, limit=20)
    for name in ("source_uri", "memory_key", "source"):
        assert (name in params) == bool(over.get(name)), name


def test_a_later_page_reads_after_its_position() -> None:
    sql = store.queue_keys_sql(_filters(), _NAMES, _KEY_NAMES, after=True)
    assert "item_time < {ct:DateTime64(3, 'UTC')}" in sql and "memory_key > {ck:String}" in sql
    assert "mid > {cm:String}" in sql
    at = NOW - timedelta(days=2)
    params = store.queue_keys_params(
        "o", NS, _filters(), aliases=(), caller="", after=(at, "decision:2", "m2"), limit=20
    )
    assert (params["ct"], params["ck"], params["cm"]) == (at, "decision:2", "m2")


@pytest.mark.parametrize("mirrored", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize(("key", "after"), [(False, False), (True, False), (False, True)])
def test_the_marked_statement_lists_marks_newest_first(
    key: bool, after: bool, mirrored: bool
) -> None:
    sql = store.marked_keys_sql(_NAMES, _KEY_NAMES, memory_key=key, after=after, mirrored=mirrored)
    for part in (
        f"WHERE org = {{org:String}} AND {_KEY_NAMES} AND action = 'reject'",
        # A mark counts while the request reads its row, under the record's name, identity
        # and id.
        "AND (namespace, memory_id, agent, user_id, session_id, memory_key) IN (",
        f"FROM loom.memory FINAL\n      WHERE org = {{org:String}} AND {_NAMES}\n",
        # Those rows are read by the names and identities the records name, a sort key
        # prefix.
        "AND (namespace, agent, user_id, session_id, memory_key)\n"
        "            IN (SELECT namespace, agent, user_id, session_id, memory_key\n"
        "                FROM loom.decision_reviews WHERE org = {org:String}"
        f" AND {_KEY_NAMES} AND action = 'reject')\n",
        "GROUP BY memory_id",
        "max(at) AS marked_at",
        "QUALIFY",
        "ORDER BY marked_at DESC, mid ASC",
    ):
        assert part in sql, part
    assert "AS memory_id" not in sql
    # The row's status decides under the ClickHouse authority; under the Postgres one
    # `loom.memory` is a copy that can lag the head the handler reads, which decides.
    assert ("AND status = 'rejected'" in sql) == (not mirrored)
    assert ("memory_key = {memory_key:String}" in sql) == key
    assert ("marked_at < {ct:DateTime64(3, 'UTC')}" in sql) == after
    # A decision its remaining sources are stating again is listed only by its key.
    assert ("NOT IN (SELECT agent, user_id, session_id, memory_key" in sql) == (not key)


# ---- the handler ----


async def test_a_page_lists_the_waiting_rows_newest_first_with_its_counts(queue: _Queue) -> None:
    first, second = queue.add(1, caller_item=True), queue.add(2)
    out = await _list()
    assert _ids(out) == [str(first.memory_id), str(second.memory_id)]
    assert (out.total, out.participant_items, out.older_total, out.next_cursor) == (2, 1, 0, "")
    (f, after, limit), *more = queue.queue_calls
    assert (after, limit, more) == (None, 20, [])
    assert f.since == NOW - timedelta(days=30)
    assert f.origins == (*MINED_ORIGINS, "recorded") and f.kinds == DEFAULT_KINDS


@pytest.mark.parametrize("origin", ["email", "issue"])
async def test_the_list_filters_to_the_decisions_of_one_kind_of_thread(
    queue: _Queue, origin: str
) -> None:
    await _list(origin=origin)
    assert {f.origins for f, _after, _limit in queue.queue_calls} == {(origin,)}


async def test_each_row_says_to_validate_its_decision_as_a_lead(queue: _Queue) -> None:
    """AC-T9: fails when a waiting meeting decision's row carries no guidance, or one that
    reads it as a decision to follow."""
    queue.add(1)
    (row,) = (await _list()).rows
    g = row.use_guidance
    assert g is not None and (g.next_step, g.review) == ("validate_lead", "none")
    assert "discussion_unconfirmed" in g.reasons
    assert row.model_dump(mode="json")["use_guidance"]["next_step"] == "validate_lead"


async def test_the_cursor_names_the_next_position_and_its_filters(queue: _Queue) -> None:
    rows = [queue.add(n) for n in (1, 2, 3)]
    one = await _list(limit=1)
    assert _ids(one) == [str(rows[0].memory_id)] and one.next_cursor
    two = await _list(limit=1, cursor=one.next_cursor)
    assert _ids(two) == [str(rows[1].memory_id)]
    assert queue.queue_calls[-1][1] == (
        NOW - timedelta(days=1),
        rows[0].memory_key,
        str(rows[0].memory_id),
    )
    three = await _list(limit=1, cursor=two.next_cursor)
    assert _ids(three) == [str(rows[2].memory_id)] and three.next_cursor == ""


async def test_the_cursor_tells_nothing_of_the_row_the_next_page_starts_after(
    queue: _Queue,
) -> None:
    """Fails when `next_cursor` can be read for the id, key or time of the row the next
    page starts after, which can be a row its caller was not served, or when a cursor in
    the readable form, whose position any holder can read, is read as a position."""
    rows = [queue.add(n) for n in (1, 2, 3)]
    one = await _list(limit=1)
    text = base64.urlsafe_b64decode(one.next_cursor + "=" * (-len(one.next_cursor) % 4))
    at = NOW - timedelta(days=1)
    for told in (str(rows[0].memory_id), rows[0].memory_key, at.isoformat()):
        assert told.encode() not in text
    digest = filters_digest(
        DecisionReviewQueueInput(org="o", namespace=NS).model_dump(exclude={"cursor", "limit"})
    )
    readable = encode_bound_cursor(
        (rq._OP, "o", NS), at, f"{digest}|{rows[0].memory_id}|{rows[0].memory_key}"
    )
    with pytest.raises(CursorInvalidError):
        await _list(limit=1, cursor=readable)


async def test_a_cursor_reads_back_only_for_the_caller_it_was_issued_to(queue: _Queue) -> None:
    """Fails when another caller's `next_cursor` reads back as a position of theirs: the
    rows a page lists, and the row it ends at, are those its own caller's lists admit."""
    queue.add(1)
    queue.add(2)
    one = await _list(limit=1)
    set_current_auth(_token("bo@acme.com"))
    with pytest.raises(CursorInvalidError):
        await _list(limit=1, cursor=one.next_cursor)


def test_a_cursor_at_a_decision_with_a_long_key_reads_back() -> None:
    """Fails when the cursor of a page that ends at a decision with a long key is refused
    as too long, or does not read back as the position and count it was issued with: no
    bound on a decision's key bounds the cursor's length."""
    scope = (rq._OP, "human:ana", "o", NS)
    at = rq._Position(NOW, "decision:" + "k" * 5_000, "m-1")
    counted = rq._ItemCount(3, 1, True)
    cursor = rq._cursor(scope, "d" * 64, at, counted)
    sent = DecisionReviewQueueInput(org="o", namespace=NS, cursor=cursor)
    assert rq._position(sent.cursor, scope, "d" * 64) == rq._Resume(at, counted)


@pytest.mark.parametrize(
    "changed",
    [
        {"source_uri": "zoom://m9"},
        {"memory_key": "decision:9"},
        {"marked_wrong": True},
        {"include_quotes": True},
        {"origin": "chat"},
        {"window_days": 0},
    ],
)
async def test_a_cursor_replayed_under_other_filters_is_refused(
    queue: _Queue, changed: dict[str, Any]
) -> None:
    queue.add(1)
    queue.add(2)
    one = await _list(limit=1)
    with pytest.raises(CursorFiltersChangedError):
        await _list(limit=1, cursor=one.next_cursor, **changed)


async def test_a_row_the_records_read_confirmed_is_dropped(queue: _Queue) -> None:
    confirmed, waiting = queue.add(1), queue.add(2)
    sha = served_content_sha256(confirmed.value)
    queue.records.append(_record(str(confirmed.memory_id), "confirm", f"human:{CY}", 1, sha))
    out = await _list()
    assert _ids(out) == [str(waiting.memory_id)]
    assert out.total == 2  # the statement's count: an upper bound


def _reads_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's label scope reads set READ_SET of the namespace's derived shadow."""

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): (READ_SET,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.mark.parametrize("shadow", [False, True], ids=["namespace", "shadow"])
async def test_the_wide_reads_go_in_one_round_before_the_turns(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, shadow: bool
) -> None:
    """The budget rests on it: the six keyed reads of a page side by side, then the turns
    around its quotes. Where the request reads a derived shadow of the namespace, the
    review records wait for the heads, which name the version of each row it is served
    (`_heads_and_records`); the other five still go in one round."""
    wide = ("edges", "heads", "decision_records", f"facts {NS}", "writer")
    if shadow:
        _reads_shadow(monkeypatch)
    queue.add(1)
    queue.round = {*wide, *(() if shadow else ("records",))}
    await _list()
    ev = queue.events
    first_end = next(i for i, e in enumerate(ev) if e.startswith("end "))
    assert queue.round <= {e.removeprefix("start ") for e in ev[:first_end]}, ev
    assert (ev.index("start records") > ev.index("end heads")) == shadow, ev
    ends = {f"end {r}" for r in (*wide, "records")}
    last_wide_end = max(i for i, e in enumerate(ev) if e in ends)
    turns = [i for i, e in enumerate(ev) if e.startswith(("start turn_maps", "start turn_texts"))]
    assert turns and min(turns) > last_wide_end, ev


async def test_a_row_whose_page_edge_is_gone_since_is_dropped(queue: _Queue) -> None:
    retired, waiting = queue.add(1), queue.add(2)
    queue.edges[_key(retired)] = [replace(queue.edges[_key(retired)][0], state="retired")]
    out = await _list()
    assert _ids(out) == [str(waiting.memory_id)]


async def test_a_head_gone_or_rejected_since_the_page_is_dropped(queue: _Queue) -> None:
    gone, rejected, waiting = queue.add(1), queue.add(2), queue.add(3)
    del queue.heads[str(gone.memory_id)]
    queue.heads[str(rejected.memory_id)] = rejected.model_copy(update={"status": "rejected"})
    assert _ids(await _list()) == [str(waiting.memory_id)]


async def test_a_key_with_an_edge_pending_its_privacy_purge_is_dropped(queue: _Queue) -> None:
    pending, waiting = queue.add(1), queue.add(2)
    stamped = replace(
        queue.edges[_key(pending)][0], source_uri="zoom://copy", state="retired", cause="erasure"
    )
    queue.edges[_key(pending)].append(stamped)
    assert _ids(await _list()) == [str(waiting.memory_id)]


async def test_window_days_zero_lists_every_date(queue: _Queue) -> None:
    old = queue.add(90)
    out = await _list(window_days=0)
    assert _ids(out) == [str(old.memory_id)]
    assert [c[0].since for c in queue.queue_calls] == [None]


async def test_an_empty_first_page_with_a_window_counts_the_older_decisions(queue: _Queue) -> None:
    queue.add(90)
    queue.add(120)
    out = await _list()
    assert (out.rows, out.total, out.older_total) == ([], 0, 2)
    (first, _, _), (second, after, limit) = queue.queue_calls
    assert first.since is not None and (second.since, after, limit) == (None, None, 0)


async def test_older_total_costs_no_statement_on_any_other_page(queue: _Queue) -> None:
    for n in (1, 2, 3, 90):
        queue.add(n)
    assert (await _list()).older_total == 0 and len(queue.queue_calls) == 1
    one = await _list(limit=2)
    assert one.next_cursor
    queue.keys = [k for k in queue.keys if k.memory_key != "decision:3"]  # attested since
    queue.queue_calls.clear()
    later = await _list(limit=2, cursor=one.next_cursor)
    assert (later.rows, later.total, later.older_total) == ([], 2, 0)
    # The empty later page reads its counts again without the cursor, in the window.
    second = next(m for m, h in queue.heads.items() if h.memory_key == "decision:2")
    assert [(after, limit) for _, after, limit in queue.queue_calls] == [
        ((NOW - timedelta(days=2), "decision:2", second), 2),
        (None, 0),
    ]
    assert all(f.since is not None for f, _, _ in queue.queue_calls)
    queue.queue_calls.clear()
    assert (await _list(window_days=0)).older_total == 0
    assert len(queue.queue_calls) == 1


async def test_needs_evidence_keeps_the_rows_the_records_read_so(queue: _Queue) -> None:
    asked, plain = queue.add(1), queue.add(2)
    sha = served_content_sha256(asked.value)
    queue.records.append(_record(str(asked.memory_id), "needs_evidence", f"human:{CY}", 1, sha))
    assert _ids(await _list(needs_evidence=True)) == [str(asked.memory_id)]
    assert queue.queue_calls[-1][0].needs_evidence is True
    assert _ids(await _list(needs_evidence=False)) == [str(plain.memory_id)]
    assert queue.queue_calls[-1][0].needs_evidence is False


async def test_the_fleet_gate_answers_503_before_any_read(queue: _Queue) -> None:
    queue.fleet = False
    with pytest.raises(OverloadedError):
        await _list()
    assert queue.calls == []


@pytest.mark.parametrize(
    "waiting_only",
    [
        {"source": "zoom"},
        {"has_check_flags": True},
        {"needs_evidence": False},
        {"participant_mine": True},
        {"source_uri": "zoom://m1"},
        {"kind": "proposed_revision"},
    ],
)
async def test_marked_wrong_refuses_a_waiting_filter(
    queue: _Queue, waiting_only: dict[str, Any]
) -> None:
    queue.fleet = False  # the filter check comes first
    with pytest.raises(ValidationError) as e:
        await _list(marked_wrong=True, **waiting_only)
    assert e.value.extra["reason"] == "filters"


async def test_marked_wrong_reads_heads_and_records_before_the_edges(queue: _Queue) -> None:
    row = queue.add(1)
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    queue.records.append(_record(mid, "reject", f"human:{CY}", 1, sha))
    queue.marks.append(store.MarkedKey(mid, NOW - timedelta(hours=1)))
    out = await _list(marked_wrong=True)
    assert _ids(out) == [mid]
    reads = [c for c in queue.calls if c in ("heads", "records", "edges")]
    assert reads[-1] == "edges" and set(reads[:2]) == {"heads", "records"}


# The marked view's page statement itself, which `_Queue` replaces with its marks.
_STORED_MARKS = store.marked_keys


def _marked_copy(*rows: MemoryRow) -> LocalCH:
    """ClickHouse's copy of `rows`, each still `active`, with Cy's mark on each, a second
    after the one before. The marks are stamped from `NOW`, not the clock: `LocalCH` runs
    its setup again before each read, so a page's marks would move past the position the
    page before named."""
    start = f"toDateTime64('{NOW:%Y-%m-%d %H:%M:%S}', 3, 'UTC')"
    held = ", ".join(
        f"('o', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{r.memory_key}', 'decision',"
        f" 'Decided.', {r.version}, '{r.memory_id}', 'active')"
        for r in rows
    )
    marks = ", ".join(
        f"('o', '{NS}', '{r.memory_id}', {start} + {n}, 'r-{n}', '{EXTRACTOR_AGENT}',"
        f" '{r.memory_key}', 'reject', 'decision.review', 'human:{CY}', {r.version})"
        for n, r in enumerate(rows, 1)
    )
    return LocalCH(
        ddl("decision_reviews"),
        ddl("decision_rederivations"),
        ddl("memory"),
        ddl("memory_versions"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, version, memory_id, status) VALUES {held}",
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        f" memory_key, action, via, actor, reviewed_version) VALUES {marks}",
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_postgres_head_decides_a_mark_whose_row_a_copy_behind_it_holds_active(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres memory authority Cy marked decision 1 wrong, and ClickHouse's copy
    of its row, behind the Postgres head, still holds it `active`; the page statement runs
    on clickhouse-local over that copy. Fails when the statement keeps a mark only while the
    copy is `rejected`: the view lists nothing and counts nothing, though the head holds the
    mark. The head decides: once it is no longer `rejected`, the row is left out."""
    row = queue.add(1)
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    queue.records.append(_record(mid, "reject", f"human:{CY}", 1, sha))
    copy = _marked_copy(row)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(rq.store, "marked_keys", functools.partial(_STORED_MARKS, ch=copy))
    out = await _list(marked_wrong=True)
    assert (_ids(out), out.total) == ([mid], 1)
    queue.heads[mid] = row
    assert _ids(await _list(marked_wrong=True)) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_page_of_withdrawn_marks_leads_to_the_standing_mark_after_it(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres memory authority the newer of two marks was withdrawn, so its head
    is `active` again. Its page is empty, counts both marks and names the next page, which
    lists the standing one. Fails when the cursor follows the rows served rather than the
    marks read: the standing mark would be out of reach."""
    standing, withdrawn = queue.add(1), queue.add(2)
    mid = str(standing.memory_id)
    queue.heads[mid] = standing.model_copy(update={"status": "rejected"})
    for row in (standing, withdrawn):
        sha = served_content_sha256(row.value)
        queue.records.append(_record(str(row.memory_id), "reject", f"human:{CY}", 1, sha))
    queue.heads[str(withdrawn.memory_id)] = withdrawn
    monkeypatch.setattr(pg, "enabled", lambda: True)
    copy = _marked_copy(standing, withdrawn)

    async def marked(*args: Any, **kwargs: Any) -> store.MarkedPage:
        page = await _STORED_MARKS(*args, ch=copy, **kwargs)
        # clickhouse-local answers a time as text, where the server's client reads a datetime.
        read = [
            m._replace(marked_at=datetime.fromisoformat(str(m.marked_at)).replace(tzinfo=UTC))
            for m in page.rows
        ]
        return page._replace(rows=read)

    monkeypatch.setattr(rq.store, "marked_keys", marked)
    first = await _list(marked_wrong=True, limit=1)
    assert (_ids(first), first.total) == ([], 2)
    assert first.next_cursor
    second = await _list(marked_wrong=True, limit=1, cursor=first.next_cursor)
    assert (_ids(second), second.next_cursor) == ([mid], "")


async def test_a_marked_row_shows_the_document_its_speaking_edge_quotes(queue: _Queue) -> None:
    """A later meeting restated the decision, so its edge speaks: the row's quote and item
    show that meeting's facts, read after the cited one's, never the cited meeting's."""
    row = queue.add(1)
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    queue.records.append(_record(mid, "reject", f"human:{CY}", 1, sha))
    queue.marks.append(store.MarkedKey(mid, NOW - timedelta(hours=1)))
    later = _edge(row, source_uri="zoom://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    link = "https://zoom.us/rec/share/later"
    queue.facts[(NS, "zoom://later")] = _facts(
        "zoom://later", title="Export review", recording_link=link
    )
    (served,) = (await _list(marked_wrong=True)).rows
    assert served.quote is not None and (served.quote.turn_id, served.quote.link) == (7, link)
    assert (served.item.title, served.item.source_uri) == ("Export review", "zoom://later")
    assert queue.calls.count(f"facts {NS}") == 2, "the cited meeting, then the quoted one"


@pytest.mark.parametrize(
    ("origin", "attended", "actions"),
    [
        ("meeting", True, ["confirm"]),
        ("meeting", False, []),
        ("document", True, ["confirm"]),
        ("document", False, []),
    ],
)
async def test_a_waiting_row_is_served_and_judged_as_the_edge_that_speaks(
    queue: _Queue, origin: str, attended: bool, actions: list[str]
) -> None:
    """The page lists a meeting decision Ana attended by that meeting, and a later source
    restated it and speaks for it: the row serves that source's origin and quote, read
    after the page's meeting, and offers her a confirm only when that source names her,
    as decision.review judges it."""
    row = queue.add(1, caller_item=True)
    later = _edge(row, origin=origin, source_uri="zoom://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    queue.facts[(NS, "zoom://later")] = _facts("zoom://later", *([ANA] if attended else []))
    (served,) = (await _list()).rows
    assert served.origin == origin
    assert served.quote is not None and served.quote.turn_id == 7
    assert (served.review_actions, served.caller_participant) == (actions, bool(actions))
    if not actions:
        assert served.review_refusals["confirm"] == "no_participant_emails"
    assert queue.calls.count(f"facts {NS}") == 2, "the page's meeting, then the quoted one"


async def test_a_waiting_row_is_filtered_by_the_origin_of_the_edge_that_speaks(
    queue: _Queue,
) -> None:
    """The page lists a meeting decision by its meeting, and a later chat restated it and
    speaks for it: a list of meeting decisions leaves the row out rather than serve it as
    a chat decision, as the marked view filters."""
    row = queue.add(1)
    later = _edge(row, origin="chat", source_uri="slack://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    assert (await _list(origin="meeting")).rows == []
    (served,) = (await _list(origin="chat")).rows
    assert served.origin == "chat"


async def test_a_waiting_row_is_kept_as_mine_by_the_attendees_of_the_edge_that_speaks(
    queue: _Queue,
) -> None:
    """Fails when the caller's own list keeps a row by the meeting that lists it while a
    later meeting the caller did not attend speaks for it: the row would say she is no
    participant and offer her no confirm."""
    row = queue.add(1, caller_item=True)
    later = _edge(row, source_uri="zoom://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    queue.facts[(NS, "zoom://later")] = _facts("zoom://later")
    assert (await _list(participant_mine=True)).rows == []
    queue.facts[(NS, "zoom://later")] = _facts("zoom://later", ANA)
    (served,) = (await _list(participant_mine=True)).rows
    assert (served.caller_participant, served.review_actions) == (True, ["confirm"])


async def test_a_participant_known_by_a_person_key_alone_takes_part(queue: _Queue) -> None:
    """Fails when a caller whose email no item records is no participant while a person
    key of theirs is a participant's or the speaker's of the edge that speaks: a chat
    speaker linked by an upstream id would be refused confirm."""
    queue.person_keys = ("k-ana",)
    queue.add(1)
    queue.facts[(NS, "zoom://m1")] = _facts("zoom://m1", participant_keys=frozenset({"k-ana"}))
    queue.add(2, speaker_keys=("k-ana",))
    queue.add(3, speaker_keys=("k-ben",))
    served = {r.memory_key: r for r in (await _list()).rows}
    for key in ("decision:1", "decision:2"):
        assert (served[key].caller_participant, served[key].review_actions) == (
            True,
            ["confirm"],
        ), key
    # A speaker's key is a participant to match: the item names someone, not the caller.
    assert served["decision:3"].caller_participant is False
    assert served["decision:3"].review_refusals["confirm"] == "not_participant"


async def test_a_waiting_row_is_kept_as_mine_by_its_owner_whatever_edge_speaks(
    queue: _Queue,
) -> None:
    """Fails when the caller's own list drops a decision she owns or decided because a
    later meeting she did not attend speaks for it, or when the page is asked for her
    decisions without the people tags of her verified spellings."""
    row = queue.add(1, caller_item=True)
    later = _edge(row, source_uri="zoom://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    queue.facts[(NS, "zoom://later")] = _facts("zoom://later")
    queue.person_keys = ("k-ana",)
    assert (await _list(participant_mine=True)).rows == []
    assert queue.people_tags[-1] == ("decision:owner:k-ana", "decision:maker:k-ana")
    for tag in ("decision:owner:k-ana", "decision:maker:k-ana"):
        queue.heads[str(row.memory_id)] = row.model_copy(update={"tags": [tag]})
        (served,) = (await _list(participant_mine=True)).rows
        assert served.memory_id == str(row.memory_id), tag


async def test_a_directory_that_fails_names_the_caller_in_no_people_tag(queue: _Queue) -> None:
    """Fails when a failed read of the caller's spellings fails the page, or matches them
    to any decision's owner or decision maker without saying so."""
    queue.add(1)
    queue.person_keys = ("k-ana",)
    queue.fail["ids"] = RuntimeError("directory unreachable")
    out = await _list()
    assert queue.people_tags[-1] == () and len(out.rows) == 1
    assert [d for d in out.degraded if d.startswith("decision_people: person_unread")]


async def test_the_caller_is_read_once_for_their_items_and_people_tags(queue: _Queue) -> None:
    """Fails when a page reads the caller's tie more than once, or does not send the page
    statement the person keys it matches the items' participants and speakers by beside
    the people tags they name."""
    queue.add(1)
    queue.person_keys = ("k-ana",)
    await _list(participant_mine=True)
    assert queue.calls.count("ids") == 1
    assert queue.person_keys_sent[-1] == frozenset({"k-ana"})
    assert queue.people_tags[-1] == ("decision:owner:k-ana", "decision:maker:k-ana")


async def test_a_waiting_row_is_kept_by_the_check_flags_it_serves(queue: _Queue) -> None:
    """Fails when `has_check_flags` keeps a row by the flags on the quote of the meeting
    that lists it while a later meeting speaks for it and serves none: the row would be
    listed as flagged and served with no flag."""
    flag = CheckFlag("number", "Friday", "quote", 0, 0, 6, 1_000, None, "")
    row = queue.add(1, check_flags=(flag,))
    later = _edge(row, source_uri="zoom://later", quotes=(_quote(turn_id=7),))
    queue.edges[_key(row)].append(
        replace(later, said_at=NOW - timedelta(hours=2), stance="restates")
    )
    queue.facts[(NS, "zoom://later")] = _facts("zoom://later")
    assert (await _list(has_check_flags=True)).rows == []
    (served,) = (await _list()).rows
    assert served.check_flags == [] and served.quote is not None and served.quote.turn_id == 7


async def test_a_waiting_row_never_speaks_by_the_edge_of_a_proposal(queue: _Queue) -> None:
    """A later chat proposed a change that waits for a reviewer: the row is served by the
    meeting that stated its text, and its proposals are read once for the page."""
    row = queue.add(1, record_ids=("rec-1",), stance="states")
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps({"outcome": "ship Friday"}),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    proposed = _edge(
        row,
        origin="chat",
        source_uri="slack://later",
        quotes=(_quote(turn_id=7),),
        record_ids=("p-1",),
        stance="changes",
        said_at=NOW - timedelta(hours=2),
    )
    queue.edges[_key(row)].append(proposed)
    queue.proposals[_key(row)] = ["p-1"]
    (served,) = (await _list()).rows
    assert served.origin == "meeting"
    assert served.quote is not None and served.quote.turn_id == 1
    assert queue.calls.count("proposals") == 1


@pytest.mark.parametrize(
    ("restated", "kinds"), [("rec-1", ["returned", "unconfirmed"]), ("rec-0", ["unconfirmed"])]
)
async def test_a_version_a_narrowing_stated_again_is_named_returned_under_any_kind(
    queue: _Queue, restated: str, kinds: list[str]
) -> None:
    """A decision the page lists under `unconfirmed` whose active version a narrowing
    stated again from the collection's other sources is served `returned` too, with who
    had confirmed it, as memory.get names it; one whose earlier version was stated again
    is not."""
    row = queue.add(1, record_ids=("rec-1",), stance="states")
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps({"outcome": "ship Friday"}),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    queue.returned[_key(row)] = {restated: ()}
    (served,) = (await _list(kind="unconfirmed")).rows
    assert served.kinds == kinds
    assert (served.returned is not None) is ("returned" in kinds)


@pytest.mark.parametrize(
    ("caller", "confirmed_by", "by_you"),
    [(ANA, f"human:{ANA}", True), (CY, f"human:{ANA}", False)],
)
async def test_a_returned_row_names_who_confirmed_the_version_stated_again(
    queue: _Queue, caller: str, confirmed_by: str, by_you: bool
) -> None:
    """Ana confirmed the first version, which a narrowing stated again; Cy confirmed a
    later one, which moved. Fails when the row names the newest standing confirmation of
    the decision, whatever version it was made on, rather than the confirmation of the
    version stated again, read from the memory versions that held its words; or names
    anyone when no standing confirmation was made on that version."""
    set_current_auth(_token(caller))
    row = queue.add(1, record_ids=("rec-1",), stance="states")
    mid = str(row.memory_id)
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps({"outcome": "ship Friday"}),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    first, later = "a" * 64, "b" * 64
    queue.records = [
        _record(mid, "confirm", f"human:{ANA}", 1, first),
        _record(mid, "confirm", f"human:{CY}", 2, later),
    ]
    writer = (row.agent, row.user_id, row.session_id, row.memory_key)
    queue.versions[writer] = [Version(10, first), Version(20, later), Version(30, "c" * 64)]
    queue.returned[_key(row)] = {"rec-1": (10,)}
    (served,) = (await _list(kind="unconfirmed")).rows
    assert served.returned is not None
    assert (served.returned.confirmed_by, served.returned.by_you) == (confirmed_by, by_you)
    queue.returned[_key(row)] = {"rec-1": (30,)}
    (served,) = (await _list(kind="unconfirmed")).rows
    assert served.returned is not None
    assert (served.returned.confirmed_by, served.returned.by_you) == ("", False)


async def test_a_failed_versions_read_serves_a_returned_row_without_its_confirmer(
    queue: _Queue,
) -> None:
    """The memory versions that name who confirmed a version a narrowing stated again
    cannot be read. Fails when the page fails, or serves the row without `returned` or
    naming anyone, or `degraded` does not say so."""
    set_current_auth(_token(ANA))
    row = queue.add(1, record_ids=("rec-1",), stance="states")
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps({"outcome": "ship Friday"}),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    first = "a" * 64
    queue.records = [_record(str(row.memory_id), "confirm", f"human:{ANA}", 1, first)]
    writer = (row.agent, row.user_id, row.session_id, row.memory_key)
    queue.versions[writer] = [Version(10, first)]
    queue.returned[_key(row)] = {"rec-1": (10,)}
    queue.fail["versions"] = RuntimeError("versions unread")
    with degradations.scoped():
        out = await _list(kind="unconfirmed")
    (served,) = out.rows
    assert served.kinds == ["returned", "unconfirmed"]
    assert served.returned is not None
    assert (served.returned.confirmed_by, served.returned.by_you) == ("", False)
    assert "decision_trust: confirmer_unread" in "\n".join(out.degraded)


SHADOW = naming.shadow_of(NS)
READ_SET = 7


def _shadow_decision(queue: _Queue, monkeypatch: pytest.MonkeyPatch, *sets: int) -> str:
    """A returned decision whose row a labelled write stored in the namespace's derived
    shadow under label set READ_SET, its record, edges and restatement kept in the
    namespace, read by a request whose label scope reads `sets` of the shadow. The keyed
    head read is the store's (`reads.heads_by_ids`) over the heads stored under the names
    its statements name; the review records stored under the shadow are a steward's request
    for evidence. Its id."""
    row = queue.add(1, record_ids=("rec-1",), stance="states")
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps({"outcome": "ship Friday"}),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    queue.returned[_key(row)] = {"rec-1": ()}
    queue.keys = [k._replace(kinds=("returned",)) for k in queue.keys]
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(
        update={"namespace": SHADOW, "label_set_id": READ_SET, "input_namespaces": ["r1#0"]}
    )
    sha = served_content_sha256(row.value)

    async def stored(org: str, ids: Sequence[str], names: str, params: Any, **kw: Any) -> Any:
        held = params.get("lk_n", [params.get("ns")])
        return [h for i, h in queue.heads.items() if i in ids and h.namespace in held]

    async def records_of(org: str, pairs: Any, **kw: Any) -> records_store.RecordsRead:
        held = [
            _record(m, "needs_evidence", f"human:{CY}", 1, sha) for n, m in pairs if n == SHADOW
        ]
        return records_store.RecordsRead({r.memory_id: [r] for r in held}, frozenset())

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): sets for t in targets or () if sets}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(memory_reads, "_clickhouse_rows_by_ids", stored)
    monkeypatch.setattr(rq, "heads_by_ids", memory_reads.heads_by_ids)
    monkeypatch.setattr(rq.decision_reviews, "records_of", records_of)
    monkeypatch.setattr(label_scope, "_loader", load)
    return mid


async def test_a_decision_row_in_the_shadow_the_request_reads_is_served(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision the page lists from the namespace's derived shadow is served under the
    namespace, with the review records stored under the shadow, as decision.review writes
    them. Fails when the keyed reads look for its head in the namespace alone, so the page
    counts a row it never serves, or fold no record stored under the shadow. A request
    that reads no set of the shadow is served none."""
    mid = _shadow_decision(queue, monkeypatch, READ_SET)
    out = await _list()
    (served,) = out.rows
    assert (served.memory_id, served.namespace, out.total) == (mid, NS, 1)
    assert served.kinds == ["returned", "unconfirmed"]
    assert served.confirmation.needs_evidence
    _shadow_decision(queue, monkeypatch)
    assert _ids(await _list()) == []


async def test_a_persons_kept_version_is_never_served_for_the_decision(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ana's kept version of a waiting decision keeps its id beside the shared version in
    the derived shadow, and is newer. Fails when the keyed reads serve the decision by the
    newest head Ana reads by its id: she would be shown her own text and hash, and
    decision.review acts on the shared version. The shared version is served."""
    row = queue.add(1)
    kept = _row(
        1,
        namespace=SHADOW,
        user_id=ANA,
        version=row.version + 1,
        value="Decided Ship item 1 on Monday.",
        label_set_id=READ_SET,
        input_namespaces=[label_scope.kept_entry(ANA)],
    )

    async def stored(org: str, ids: Sequence[str], names: str, params: Any, **kw: Any) -> Any:
        held = params.get("lk_n", [params.get("ns")])
        return [h for h in (row, kept) if str(h.memory_id) in ids and h.namespace in held]

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): (READ_SET,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(memory_reads, "_clickhouse_rows_by_ids", stored)
    monkeypatch.setattr(rq, "heads_by_ids", memory_reads.heads_by_ids)
    monkeypatch.setattr(label_scope, "_loader", load)
    (served,) = (await _list()).rows
    assert (served.memory_id, served.content_sha256) == (str(row.memory_id), row.content_sha256)


async def test_the_worklist_lists_the_shadow_decisions_the_queue_serves(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the worklist's `discussion_decision` entries, read from the key page,
    name a decision of the namespace's derived shadow that decision.review_queue then
    drops from its rows."""
    from server.memory.app import worklist as worklist_app
    from server.memory.domain.worklist import Caller

    async def ready() -> bool:
        return True

    monkeypatch.setattr(worklist_app, "review_fleet_ready", ready)
    monkeypatch.setattr(worklist_app, "utc_now", lambda: NOW)
    mid = _shadow_decision(queue, monkeypatch, READ_SET)
    total, _capped, entries = await worklist_app._discussion_decisions(
        "o", NS, 10, Caller("writer", ANA)
    )
    assert (total, [e.ref for e in entries]) == (1, [mid])
    assert _ids(await _list()) == [e.ref for e in entries]


async def test_the_key_view_refuses_each_action_of_a_shadow_decision_its_sources_restate(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision whose row a labelled write stored in the derived shadow, while a privacy
    removal has its remaining sources stating its version again: the re-derivation is kept
    under the namespace's key. Fails when the `memory_key` view reads it under the shadow's
    key, so the row offers confirm and reject that decision.review refuses as
    `rederiving`."""
    mid = _shadow_decision(queue, monkeypatch, READ_SET)
    row = queue.heads[mid]
    stored = (NS, row.agent, row.user_id, row.session_id, row.memory_key)

    async def pending_of(org: str, keys: Any, **kw: Any) -> dict[Any, set[str]]:
        return {k: {"rec-1"} for k in keys if k == stored}

    monkeypatch.setattr(decision_trust.decision_rederivations, "pending_of", pending_of)
    queue.writer = True
    (served,) = (await _list(memory_key=row.memory_key)).rows
    assert served.review_actions == []
    assert served.review_refusals == dict.fromkeys(["confirm", "reject", "withdraw"], "rederiving")


# A version of a derived-shadow decision the caller does not read, and the version 0 a build
# before migration 535 stores.
HIDDEN = [pytest.param(100, id="unread_version"), pytest.param(0, id="older_build")]


def _stored_apart(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, **over: Any
) -> tuple[str, MemoryRow, str]:
    """A waiting decision whose row a labelled write stored in the derived shadow, served
    at version 200, which Ana, whose label scope reads that shadow, writes in: its id, head
    and served hash."""
    _reads_shadow(monkeypatch)
    row = queue.add(1)
    mid = str(row.memory_id)
    head = row.model_copy(update={"namespace": SHADOW, "version": 200, **over})
    queue.heads[mid] = head
    queue.writer = True
    return mid, head, served_content_sha256(row.value)


def _made_on(queue: _Queue, version: int, *records: ReviewRecord) -> None:
    queue.records.extend(records)
    queue.made_on.update((r.review_id, version) for r in records)


@pytest.mark.parametrize("version", HIDDEN)
async def test_a_shadow_decision_folds_no_record_of_a_version_its_caller_does_not_read(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Ana's confirm of a waiting decision stored in the derived shadow, and a steward's
    request for evidence, made on a version of its row she does not read, or stored by an
    older build with no version. Fails when the records are read without the heads'
    `apart`, which folds every record of the row's name and id: the row is dropped as
    confirmed, or served confirmed with a withdraw offered to Ana, and the needs_evidence
    filter keeps it. Records made on the version served fold."""
    mid, head, sha = _stored_apart(queue, monkeypatch)
    _made_on(
        queue,
        version,
        _record(mid, "confirm", f"human:{ANA}", 1, sha),
        _record(mid, "needs_evidence", f"human:{CY}", 2, sha),
    )
    (served,) = (await _list()).rows
    assert (served.confirmation.state, served.confirmation.needs_evidence) == ("unconfirmed", False)
    assert "confirm" in served.review_actions and "withdraw" not in served.review_actions
    assert queue.apart[-1] == [
        records_store.Apart(SHADOW, head.agent, "-", "-", head.memory_key, mid, 200)
    ]
    assert _ids(await _list(needs_evidence=True)) == []
    _made_on(queue, 200, _record(mid, "needs_evidence", f"human:{CY}", 3, sha))
    assert _ids(await _list(needs_evidence=True)) == [mid]
    _made_on(queue, 200, _record(mid, "confirm", f"human:{ANA}", 4, sha))
    assert _ids(await _list()) == []  # confirmed


@pytest.mark.parametrize("version", HIDDEN)
async def test_a_mark_of_a_version_its_caller_does_not_read_serves_no_marked_row(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Ana's mark of a decision stored in the derived shadow, made on a version of its row
    she does not read, or stored by an older build with no version. Fails when the marked
    view folds every record of the row's name and id: the row is served marked wrong, with
    a withdraw of a mark no read of hers holds offered to her. A mark made on the version
    served is served, with its withdraw."""
    mid, _head, sha = _stored_apart(queue, monkeypatch, status="rejected")
    queue.marks.append(store.MarkedKey(mid, NOW - timedelta(hours=1)))
    _made_on(queue, version, _record(mid, "reject", f"human:{ANA}", 1, sha))
    assert (await _list(marked_wrong=True)).rows == []
    _made_on(queue, 200, _record(mid, "reject", f"human:{ANA}", 2, sha))
    (served,) = (await _list(marked_wrong=True)).rows
    assert served.confirmation.marked_wrong is not None and "withdraw" in served.review_actions


@pytest.mark.parametrize("read", ["records", "heads"])
async def test_a_failed_records_or_heads_read_fails_the_request(queue: _Queue, read: str) -> None:
    queue.add(1)
    queue.fail[read] = RuntimeError(f"{read} unread")
    with pytest.raises(RuntimeError):
        await _list()


async def test_a_failed_facts_read_serves_its_rows_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.fail_facts.add(NS)
    with degradations.scoped():
        out = await _list()
    (row,) = out.rows
    assert (row.review_actions, row.review_refusals, row.caller_participant) == ([], {}, False)
    assert "decision_trust: item_facts_unread" in "\n".join(out.degraded)


async def test_a_failed_role_read_serves_every_row_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.add(2)
    queue.fail["writer"] = RuntimeError("grant unread")
    with degradations.scoped():
        out = await _list()
    assert [r.review_actions for r in out.rows] == [[], []]
    assert [r.review_refusals for r in out.rows] == [{}, {}]
    assert "decision_trust: roles_unread" in "\n".join(out.degraded)


async def test_unread_spellings_serve_every_row_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.fail["ids"] = RuntimeError("directory unread")
    with degradations.scoped():
        out = await _list()
    assert out.rows[0].review_actions == [] and out.rows[0].caller_participant is False
    assert "decision_trust: roles_unread" in "\n".join(out.degraded)
