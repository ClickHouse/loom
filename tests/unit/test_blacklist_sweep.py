"""Blacklist sweep: a pattern reaches the rows written before it."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from server.core import audit_label, diagnostics, label_scope, request_work
from server.core.ch import sequential_reads_active
from server.core.lease_writes import FenceUnavailableError
from server.core.seal import SEALED
from server.memory.app import blacklist_sweep as bs
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.sealed_memory import CONTENT_FIELDS
from server.memory.store import pg_memory
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.pg_memory import AdmissionContendedError
from server.observability import degradations, ledger
from server.transport.http import server_timing_header
from tests.unit.memory_rows import CONTENT_KEY, sealed


def test_sweep_where_mirrors_the_in_process_matcher() -> None:
    where, params = bs.sweep_where("substring", "namespace", "personal")
    assert "positionCaseInsensitiveUTF8(value, {pat:String}) > 0" in where
    assert params == {"names": ["personal", "personal~derived"]}
    assert "namespace IN {names:Array(String)}" in where and "tombstoned_at IS NULL" in where
    where_re, params_re = bs.sweep_where("regex", "org", "personal")
    assert "match(value, {pat:String})" in where_re and "namespace" not in where_re
    assert params_re == {}


class _CH:
    """The match query's rows, its statement counted on the request bound with bytes read
    by the rows it returns."""

    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail = rows, fail
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.queries.append((" ".join(sql.split()), dict(params or {})))
        if self.fail:
            raise RuntimeError("Regexp (?<=x) — lookbehind not supported")
        _statement(len(self.rows))
        return list(self.rows)


async def test_sweep_tombstones_matches_through_the_cascade_and_records_drops(monkeypatch) -> None:
    calls: dict[str, Any] = {}

    row = SimpleNamespace(
        org="o",
        namespace="a",
        agent="ag",
        user_id="-",
        session_id="-",
        memory_key="k1",
        memory_id="m1",
    )

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        # One call per namespace: a restored namespace keeps the memory ids.
        calls.setdefault("ids", []).extend((namespace, mid) for mid in ids)
        calls["override"] = update(row) if update else {}
        return [{"memory_id": mid, "version": 7} for mid in ids]

    announced: list[tuple[str, dict[str, Any]]] = []

    async def fake_announce(changes):
        announced.extend(changes)

    drops: list[tuple[str, str, str, str, int]] = []
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr(
        "server.memory.app.drops.record_drop",
        lambda org, ns, stage, reason, *, item="", n=1: drops.append((org, ns, stage, reason, n)),
    )
    ch = _CH(
        [
            {"memory_id": "m1", "namespace": "a", "served": 1},
            {"memory_id": "m2", "namespace": "a", "served": 1},
            {"memory_id": "m3", "namespace": "b", "served": 1},
        ]
    )
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type="substring",
        scope="org",
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.truncated) == (3, 3, False)
    assert calls["ids"] == [("a", "m1"), ("a", "m2"), ("b", "m3")]
    assert calls["override"] == {"expire_reason": "blacklist.sweep:p1"}
    # One event per row the cascade tombstoned, at the version it wrote.
    assert [(event, change["memory_id"], change["version"]) for event, change in announced] == [
        ("memory.tombstoned", "m1", 7),
        ("memory.tombstoned", "m2", 7),
        ("memory.tombstoned", "m3", 7),
    ]
    assert sorted(drops) == [
        ("o", "a", "blacklist.sweep", "pattern:p1", 2),
        ("o", "b", "blacklist.sweep", "pattern:p1", 1),
    ]
    sql, params = ch.queries[0]
    assert "FROM loom.memory FINAL" in sql and params["pat"] == "secret" and params["org"] == "o"
    assert "namespace IN {names:Array(String)}" not in sql  # org scope: the whole org


async def test_a_match_the_caller_cannot_read_goes_unannounced(monkeypatch) -> None:
    """A namespace pattern matches the namespace and its derived shadow; a match the
    caller's label scope does not admit is tombstoned, but never counted, announced or
    recorded."""
    tombstoned: list[tuple[str, str]] = []

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        tombstoned.extend((namespace, mid) for mid in ids)
        return [{"memory_id": mid, "version": 7} for mid in ids]

    announced: list[Any] = []

    async def fake_announce(changes):
        announced.extend(changes)

    drops: list[str] = []
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr(
        "server.memory.app.drops.record_drop", lambda org, ns, *a, **k: drops.append(ns)
    )
    ch = _CH(
        [
            {"memory_id": "m1", "namespace": "a", "served": 1},
            {"memory_id": "m2", "namespace": "a~derived", "served": 0},
        ]
    )
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type="substring",
        scope="namespace",
        ch=ch,
    )
    assert (res.matched, res.tombstoned) == (1, 1)
    assert sorted(tombstoned) == [("a", "m1"), ("a~derived", "m2")]
    assert [change["memory_id"] for _, change in announced] == ["m1"]
    assert drops == ["a"]
    sql, params = ch.queries[0]
    assert params["names"] == ["a", "a~derived"] and "AS served" in sql


async def test_matches_the_caller_cannot_read_neither_truncate_nor_crowd_out_its_own(
    monkeypatch,
) -> None:
    """The matches are paged by whether the caller reads them: hidden ones past the limit
    leave `truncated` false and take no read match's place."""
    tombstoned: list[str] = []

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        tombstoned.extend(ids)
        return [{"memory_id": mid, "version": 7} for mid in ids]

    async def fake_announce(changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    hidden = [{"memory_id": f"h{i}", "namespace": "a~derived", "served": 0} for i in range(4)]
    read = [{"memory_id": f"m{i}", "namespace": "a", "served": 1} for i in range(2)]
    ch = _CH([*hidden, *read])
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x",
        pattern_type="substring",
        scope="namespace",
        limit=3,
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.truncated) == (2, 2, False)
    assert sorted(tombstoned) == ["h0", "h1", "h2", "m0", "m1"]
    sql, params = ch.queries[0]
    assert "LIMIT {lim:UInt32} BY served" in sql and params["lim"] == 4


def _sweep(rows: list[dict[str, Any]]) -> Any:
    return bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="secret",
        pattern_type="substring",
        scope="namespace",
        ch=_CH(rows),
    )


_SERVED = {"memory_id": "m1", "namespace": "a", "served": 1}
_HIDDEN = {"memory_id": "m2", "namespace": "a~derived", "served": 0}


async def test_a_failure_over_matches_the_caller_cannot_read_answers_as_no_match(
    monkeypatch,
) -> None:
    """Fails when a sweep whose only matches are rows the caller cannot read answers an
    unwritten removal record with an error, or one that tombstoned the caller's matches
    names a failed tombstone of the others: a sweep without them answers neither, so the
    difference would say they exist. The record of a sweep with a match the caller reads
    still fails the call."""
    from server.core import governance_journal
    from server.core.errors import GovernanceOutboxUnavailable

    async def no_record(*_a: Any, **_kw: Any) -> list[str]:
        raise GovernanceOutboxUnavailable()

    async def cascade(org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None):
        if namespace == "a~derived":
            raise RuntimeError("the store is down")
        return [{"memory_id": mid, "version": 7} for mid in ids]

    async def announce(changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    assert await _sweep([_SERVED, _HIDDEN]) == bs.SweepResult("p", 1, 1, False)
    monkeypatch.setattr(governance_journal, "record", no_record)
    assert await _sweep([_HIDDEN]) == await _sweep([]) == bs.SweepResult("p", 0, 0, False)
    with pytest.raises(GovernanceOutboxUnavailable):
        await _sweep([_SERVED])


@pytest.mark.parametrize("pattern_type", ["substring", "regex"])
async def test_a_row_rewritten_since_the_match_stays(monkeypatch, pattern_type: str) -> None:
    """Fails when, on ClickHouse alone, a sweep tombstones a row for a text replaced or
    redacted since the match, or matches with a read a lagging replica may answer."""
    texts = {"m1": '"the secret"', "m2": '"nothing to hide"', "m3": '"[REDACTED]"'}
    sequential: list[bool] = []

    class _Matched(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            sequential.append(sequential_reads_active())
            return await super().query_all(sql, params)

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        heads = [SimpleNamespace(memory_id=mid, value_text=texts[mid]) for mid in ids]
        return [{"memory_id": h.memory_id, "version": 7} for h in heads if not skip(h)]

    async def fake_announce(_changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *_a, **_k: None)
    ch = _Matched([{"memory_id": mid, "namespace": "a", "served": 1} for mid in texts])
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type=pattern_type,
        scope="namespace",
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.error) == (3, 1, "")
    assert sequential == [True]


async def test_sweep_reports_truncation_and_a_failed_regex(monkeypatch) -> None:
    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        return [{"memory_id": mid} for mid in ids]

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    rows = [{"memory_id": f"m{i}", "namespace": "a", "served": 1} for i in range(4)]
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x",
        pattern_type="substring",
        scope="namespace",
        limit=3,
        ch=_CH(rows),
    )
    assert res.matched == 3 and res.tombstoned == 3 and res.truncated is True
    # a regex the write path cannot run (not RE2's, or over its size) is the caller's to
    # fix: the reason names it, and no query runs
    unrunnable = _CH([])
    for pattern, why in (("(?<=x)y", "not a valid RE2"), ("[a-z]{900}é{900}", "RE2 instructions")):
        bad = await bs.sweep_pattern(
            org="o",
            namespace="a",
            pattern_id="p",
            pattern=pattern,
            pattern_type="regex",
            scope="namespace",
            ch=unrunnable,
        )
        assert bad.matched == 0 and why in bad.error and unrunnable.queries == []
    # any other failure: the driver's text (the statement, the server's address) stays
    # in the log
    down = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x+y",
        pattern_type="regex",
        scope="namespace",
        ch=_CH([], fail=True),
    )
    assert down.matched == 0 and down.error == "the match query failed (RuntimeError)"


@pytest.mark.parametrize(
    ("pattern", "recorded"),
    [
        ("secret", {"pattern": "secret"}),
        # 4096 characters of four bytes each: named by its hash, which keeps the record
        # under the body bound
        (
            "\U0001f600" * 4096,
            {
                "pattern_sha256": hashlib.sha256(("\U0001f600" * 4096).encode()).hexdigest(),
                "pattern_length": 4096,
            },
        ),
    ],
)
async def test_the_sweep_records_its_pattern_within_the_body_bound(
    monkeypatch, pattern: str, recorded: dict[str, Any]
) -> None:
    from server.core.store import governance_outbox
    from server.settings import settings

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        return [{"memory_id": mid, "version": 7} for mid in ids]

    written: list[dict[str, Any]] = []

    async def insert_ch(rows, *, ch=None):
        written.extend(rows)

    async def announce(changes):
        return None

    monkeypatch.setattr(settings, "document_object_store", "s3")  # a journal store
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern=pattern,
        pattern_type="substring",
        scope="namespace",
        ch=_CH([{"memory_id": "m1", "namespace": "a", "served": 1}]),
    )
    assert res.tombstoned == 1 and res.error == ""
    (row,) = written
    assert row["kind"] == "blacklist.sweep"
    assert json.loads(row["body"]) == {
        "pattern_id": "p1",
        **recorded,
        "pattern_type": "substring",
        "scope": "namespace",
    }


async def test_add_with_sweep_reports_the_swept_count(monkeypatch) -> None:
    import server.memory.app.blacklist as h
    from server.memory.api.models_blacklist import BlacklistAddInput

    inserted: list[dict[str, Any]] = []

    async def fake_insert(row):
        inserted.append(row)

    async def fake_bump(**kw):
        return None

    async def fake_sweep(**kw):
        return bs.SweepResult(kw["pattern_id"], 5, 5, False)

    monkeypatch.setattr(h.blacklist_repo, "insert_row", fake_insert)
    monkeypatch.setattr(h, "_bump_version", fake_bump)
    monkeypatch.setattr(h, "invalidate_cache", lambda org: None)
    monkeypatch.setattr("server.memory.app.blacklist_sweep.sweep_pattern", fake_sweep)
    out = await h.handle_blacklist_add(
        BlacklistAddInput(org="o", namespace="a", pattern="secret", sweep=True)
    )
    assert out.swept == 5 and out.swept_truncated is False and inserted[0]["pattern"] == "secret"
    plain = await h.handle_blacklist_add(BlacklistAddInput(org="o", namespace="a", pattern="s2"))
    assert plain.swept == 0


async def test_sweep_op_404s_on_an_unknown_pattern(monkeypatch) -> None:
    from fastapi import HTTPException

    import server.memory.app.blacklist as h
    from server.memory.api.models_blacklist import BlacklistSweepInput

    async def none(*a, **k):
        return None

    monkeypatch.setattr(h.blacklist_repo, "find_active_pattern", none)
    with pytest.raises(HTTPException) as ei:
        await h.handle_blacklist_sweep(BlacklistSweepInput(org="o", namespace="a", pattern_id="zz"))
    assert ei.value.status_code == 404


def test_sweep_is_hidden_from_the_mcp_chat_surface() -> None:
    from server.operations.toolsets import _MCP_HIDDEN_OPS

    assert "blacklist.sweep" in _MCP_HIDDEN_OPS and "blacklist.add" not in _MCP_HIDDEN_OPS


async def _matched_in_authority(
    monkeypatch: pytest.MonkeyPatch,
    reader: label_scope.LabelScope,
    *heads: dict[str, Any],
    scoped: str | None = "a",
    limit: int = 10,
) -> tuple[list[tuple[str, str, int]], list[Any]]:
    """What the Postgres match answers over the authority's live heads `heads`, each match
    with whether `reader` reads it, judged with the pattern `secret`; and each read it
    sent, as (namespace, after, limit)."""
    asked = _authority(monkeypatch, *heads)
    rows = await bs._authority_matches(
        "o", scoped, bs._matcher("secret", "substring"), reader, limit
    )
    return [(r["namespace"], r["memory_id"], r["served"]) for r in rows], asked


async def test_the_authority_is_read_under_the_namespace_and_its_shadow(monkeypatch) -> None:
    """Fails when, under Postgres, a namespace pattern reads the heads of the namespace
    alone, or an org pattern those of one namespace: a match held under the derived shadow,
    or in another namespace of the org, would stay live. One the caller cannot read is
    answered as such."""
    heads = (
        _live("a", "m-target", "a secret"),
        _live("a~derived", "m-shadow", "the secret again"),
        _live("a~derived", "m-other", "nothing to see"),
        _live("b", "m-elsewhere", "secret too"),
    )
    reader = label_scope.LabelScope(targets=("a",))
    rows, asked = await _matched_in_authority(monkeypatch, reader, *heads)
    assert rows == [("a", "m-target", 1), ("a~derived", "m-shadow", 0)]
    assert [(name, after) for name, after, _ in asked] == [("a", None), ("a~derived", None)]
    org_wide = label_scope.LabelScope(targets=None)
    rows, asked = await _matched_in_authority(monkeypatch, org_wide, *heads, scoped=None)
    assert sorted(rows) == [
        ("a", "m-target", 1),
        ("a~derived", "m-shadow", 0),
        ("b", "m-elsewhere", 1),
    ]
    assert [(name, after) for name, after, _ in asked] == [(None, None)]


async def test_a_head_of_the_authority_is_answered_for_only_when_its_labels_admit_it(
    monkeypatch,
) -> None:
    """Fails when a head of the authority is judged by its name alone: a target head
    carrying a removal entry the caller does not hold, or a shadow head of a label set it
    reads, would be counted and announced, or not, by the name it is stored under."""
    reader = label_scope.LabelScope(
        targets=("a",), shadows={"a~derived": (7,)}, unheld={"a": ("m#0:everyone",)}
    )
    rows, _ = await _matched_in_authority(
        monkeypatch,
        reader,
        _live("a", "m-removed", "a secret", reach_removed=["m#0:everyone"]),
        _live("a~derived", "m-read", "a secret", label_set_id=7),
        _live("a~derived", "m-unread", "a secret", label_set_id=8),
    )
    assert sorted(rows) == [
        ("a", "m-removed", 0),
        ("a~derived", "m-read", 1),
        ("a~derived", "m-unread", 0),
    ]


async def test_a_head_of_the_authority_in_a_capped_shadow_is_judged_by_its_entries(
    monkeypatch,
) -> None:
    """Fails when a head of the authority is read without the entries it carries: in a
    shadow whose label sets the loader could not read whole, a head is judged by the
    entries the request holds, so one its caller reads would go unannounced and be left
    out of `swept`, where ClickHouse's term judges the same row read. One that carries an
    entry the caller does not hold goes unannounced."""
    held = "a#1"

    def label(entries: list[str]) -> int:
        return label_scope.label_identity(entries, 0)

    reader = label_scope.LabelScope(
        targets=("a",),
        capped=frozenset({"a~derived"}),
        admit=label_scope.AdmitContext(allowed=frozenset({held})),
    )
    rows, _ = await _matched_in_authority(
        monkeypatch,
        reader,
        _live(
            "a~derived", "m-read", "a secret", label_set_id=label([held]), input_namespaces=[held]
        ),
        _live(
            "a~derived",
            "m-unread",
            "a secret",
            label_set_id=label([held, "x#1"]),
            input_namespaces=[held, "x#1"],
        ),
    )
    assert rows == [("a~derived", "m-read", 1), ("a~derived", "m-unread", 0)]


async def test_the_authority_match_takes_the_page_clickhouse_takes(monkeypatch) -> None:
    """Fails when the match over the authority's heads takes other rows than ClickHouse's
    page: a deleted head (by its stamp or its status), more than `limit + 1` of a kind, or
    the rows a person stands behind before the others. Or when its read goes on past the
    page of the caller's matches nobody stands behind, which no later head can displace,
    or stops before it."""
    monkeypatch.setattr(bs, "HEAD_PAGE", 2)
    reader = label_scope.LabelScope(targets=("a",))
    pinned = {"pinned": 1, "pinned_by": "user:p"}
    heads = (
        _live("a", "m0", "secret", **pinned),
        _live("a", "m1", "secret", status="tombstoned"),
        _live("a", "m2", "secret"),
        _live("a", "m3", "no match"),
        _live("a", "m4", "secret"),
        _live("a", "m5", "secret"),
        _live("a~derived", "h0", "secret", **pinned),
        _live("a~derived", "h1", "secret"),
        _live("a~derived", "h2", "secret"),
    )
    pages = [None, "k-m1", "k-m3"]
    # Two of the caller's matches nobody stands behind fill a page of `limit` 1 on the
    # target's third page of two heads: the read ends there, before the shadow.
    rows, asked = await _matched_in_authority(monkeypatch, reader, *heads, limit=1)
    assert rows == [("a", "m2", 1), ("a", "m4", 1)]
    assert [(name, after and after[-1]) for name, after, _ in asked] == [("a", p) for p in pages]
    # A page it does not fill reads the whole scope: the rows a person stands behind come
    # last in each kind, and each kind takes `limit + 1`.
    rows, asked = await _matched_in_authority(monkeypatch, reader, *heads, limit=3)
    assert rows == [
        *[("a", mid, 1) for mid in ("m2", "m4", "m5", "m0")],
        *[("a~derived", mid, 0) for mid in ("h1", "h2", "h0")],
    ]
    assert [(name, after and after[-1]) for name, after, _ in asked] == [
        *[("a", p) for p in (*pages, "k-m5")],
        *[("a~derived", p) for p in (None, "k-h1")],
    ]


async def test_the_authority_s_heads_are_opened_and_judged_off_the_event_loop(
    monkeypatch,
) -> None:
    """Fails when a page of the authority's heads is opened (its content decrypted and
    decompressed, its JSON parsed) or judged on the event loop: the sweep reads every live
    head of its scope, so each page would hold every other request of the process for as
    long as it takes. The sweep's thread opens and judges it; the loop only awaits."""
    threads: list[str] = []
    open_row = pg_memory.open_row

    def opened(row: Any, key: Any) -> Any:
        threads.append(threading.current_thread().name)
        return open_row(row, key)

    monkeypatch.setattr(pg_memory, "open_row", opened)
    judge = bs._matcher("secret", "substring")

    def matches(text: str) -> bool:
        threads.append(threading.current_thread().name)
        return judge(text)

    asked = _authority(
        monkeypatch, *(_live("a", f"m{i}", "a secret" if i % 2 else "none") for i in range(5))
    )
    rows = await bs._authority_matches(
        "o", "a", matches, label_scope.LabelScope(targets=("a",)), limit=10
    )
    assert [(r["memory_id"], r["served"]) for r in rows] == [("m1", 1), ("m3", 1)]
    assert len(asked) == 2  # the target, then its shadow, which holds none
    assert len(threads) == 10, threads  # each head opened, then judged
    assert {name.rsplit("_", 1)[0] for name in threads} == {"loom-sweep"}


class _Heads:
    """The rows of a store and the cascade over them: each call reads its rows' heads and
    judges them, and lands on all it kept or, when one moved since, on none. `moves` names
    how often a row's head moves under a call; `then` changes the row as it moves. Holds
    what the sweep announced and recorded, and the ids of every call. Each call is a
    statement on the request bound, and notes the label of each row it builds a version of
    for the request's audit rows, as `build_memory_version_row` does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, texts: dict[str, str]) -> None:
        self.heads = {mid: SimpleNamespace(memory_id=mid, value_text=t) for mid, t in texts.items()}
        self.moves: dict[str, int] = {}
        self.then: dict[str, dict[str, Any]] = {}
        self.busy: set[str] = set()
        self.calls: list[list[str]] = []
        self.announced: list[str] = []
        self.drops: list[tuple[str, int]] = []
        monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", self.cascade)
        monkeypatch.setattr("server.memory.app.webhooks.announce", self.announce)
        monkeypatch.setattr(
            "server.memory.app.drops.record_drop",
            lambda _org, ns, *_a, n=1, **_k: self.drops.append((ns, n)),
        )

    async def cascade(
        self, org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        self.calls.append(list(ids))
        _statement(len(ids), postgres=bs.pg.enabled())
        if self.busy & set(ids):
            raise FenceUnavailableError("the key's fence is held")
        kept = [mid for mid in ids if mid in self.heads and not skip(self.heads[mid])]
        for mid in kept:
            audit_label.note({"org": org, "namespace": namespace, "memory_id": mid})
        moved = [mid for mid in kept if self.moves.get(mid, 0) > 0]
        for mid in moved:
            self.moves[mid] -= 1
            vars(self.heads[mid]).update(self.then.get(mid, {}))
        if moved:
            raise AdmissionContendedError("the memory changed while it was read")
        for mid in kept:
            del self.heads[mid]
        return [{"memory_id": mid, "version": 7} for mid in kept]

    async def announce(self, changes: Any) -> None:
        self.announced += [change["memory_id"] for _, change in changes]


def _matched(*ids: str, ns: str = "a", served: int = 1) -> list[dict[str, Any]]:
    return [{"memory_id": mid, "namespace": ns, "served": served} for mid in ids]


async def test_a_moved_row_is_judged_again_and_the_rest_of_its_part_lands(monkeypatch) -> None:
    """Fails when one head that moved between the read and the insert refuses the rows read
    beside it, or when a row rewritten clean meanwhile is deleted, counted, announced or
    recorded."""
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(7)})
    store.moves = {"m2": 1, "m5": 1}
    store.then = {"m2": {"value_text": "nothing to hide"}}
    res = await _sweep(_matched(*store.heads))
    assert res == bs.SweepResult("p", 7, 6, False)
    assert set(store.heads) == {"m2"}
    assert sorted(store.announced) == ["m0", "m1", "m3", "m4", "m5", "m6"]
    assert store.drops == [("a", 6)]


async def test_a_sweep_deletes_a_namespaces_rows_in_parts_recorded_together(monkeypatch) -> None:
    """Fails when one insert holds the fences of every key of a large sweep, or when each
    part of a namespace writes a drop row of its own."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(5)})
    res = await _sweep(_matched(*store.heads))
    assert store.calls == [["m0", "m1"], ["m2", "m3"], ["m4"]]
    assert (res.tombstoned, res.error) == (5, "") and store.drops == [("a", 5)]


@pytest.mark.parametrize("authority", [False, True], ids=["clickhouse", "postgres"])
async def test_a_row_that_keeps_moving_is_answered_in_error_after_the_others_landed(
    monkeypatch, authority: bool
) -> None:
    """Fails when a sweep tries one contended row without a bound, or stops at it: the parts
    after it and the matches the caller cannot read would stay. The same rows match on
    ClickHouse and, under Postgres, in the authority."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    heads = [*_live_heads("m0", "m1", "m2"), _live("a~derived", "h1", "a secret")]
    _sweep_stores(monkeypatch, *heads, postgres=authority)
    store = _Heads(monkeypatch, dict.fromkeys(("m0", "m1", "m2", "h1"), "a secret"))
    store.moves = {"m0": 10**6}
    res = await _sweep([*_matched("m0", "m1", "m2"), *_matched("h1", ns="a~derived", served=0)])
    assert set(store.heads) == {"m0"}
    assert store.calls.count(["m0"]) == CONTENDED_TRIES
    assert store.announced == ["m1", "m2"] and sum(n for _, n in store.drops) == 2
    assert (res.matched, res.tombstoned) == (3, 2)
    assert res.error.startswith("ADMISSION_CONTENDED")


def _live_heads(*ids: str, ns: str = "a") -> list[dict[str, Any]]:
    return [_live(ns, mid, "a secret") for mid in ids]


def _sweep_stores(
    monkeypatch: pytest.MonkeyPatch, *heads: dict[str, Any], postgres: bool = True
) -> list[tuple[Any, ...]]:
    """The stores a sweep reads beside its match: the Postgres authority holding the live
    heads `heads` (with `postgres` False, ClickHouse alone, whose match the test's
    ClickHouse answers), a label scope that reads the namespace alone, a protection gate
    that protects nothing, and a governance journal that keeps what it records. Each read
    of Postgres or of the protection rules, and each record, is a statement on the request
    bound, as its store client counts it; the label scope is read from no store here.
    Returns the governance records the sweep writes, as (kind, org, namespace, filed_on,
    body)."""
    from server.core import pg

    records: list[tuple[Any, ...]] = []

    async def reads_all(*_a: Any, **_k: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("a",))

    async def deletes_all(*_a: Any, **_k: Any) -> Any:
        _statement(1)
        return lambda _head: False

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        batch = [changes] if isinstance(changes, bs.governance_journal.Change) else changes
        records.extend((c.kind, c.org, c.namespace, c.filed_on, c.body) for c in batch)
        _statement(1, postgres=postgres)
        return [c.record_id for c in batch]

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _authority(monkeypatch, *heads)
    monkeypatch.setattr(bs.label_scope, "scope", reads_all)
    monkeypatch.setattr(bs.protection_gate, "skipper", deletes_all)
    monkeypatch.setattr(bs.governance_journal, "record", record)
    return records


def _live(ns: str, mid: str, text: str, **over: Any) -> dict[str, Any]:
    """A live head of the authority, its stored row decoded, `value` the stored JSON text:
    `_authority` serves it sealed, as `pg_memory.swept_heads` reads it."""
    row = {"org": "o", "namespace": ns, "agent": "-", "user_id": "-", "session_id": "-"}
    return pg_memory.decode_row(
        {
            **row,
            "memory_key": f"k-{mid}",
            "memory_id": mid,
            "memory_type": "semantic",
            "value": json.dumps(text),
            "status": "active",
            "version": 1,
            "content_sha256": "",
            **over,
        }
    )


def _swept(head: dict[str, Any]) -> dict[str, Any]:
    """`head` as `pg_memory.swept_heads` answers it: its typed columns, and only the fields
    the sweep reads (`SWEPT_FIELDS`), sealed under its content key, as JSON text."""
    stored = sealed(pg_memory.encode_row(head))
    plain = [f for f in pg_memory.SWEPT_FIELDS if f not in CONTENT_FIELDS]
    fields = {f: stored[f] for f in (*plain, SEALED) if stored.get(f) is not None}
    return {
        **{col: head[col] for col in TYPED_HEAD_FIELDS},
        "row": json.dumps(fields),
        "content_key": CONTENT_KEY,
    }


def _authority(monkeypatch: pytest.MonkeyPatch, *heads: dict[str, Any]) -> list[Any]:
    """The authority's live heads `heads`, read a page at a time in key order, sealed: those
    of the namespace asked for, or of the whole org for None. Each read is a statement on
    the request bound. Returns each read's (namespace, after, limit)."""
    asked: list[Any] = []

    async def page(org: str, namespace: str | None, *, after: Any, limit: int) -> list[Any]:
        asked.append((namespace, after, limit))
        _statement(postgres=True)
        held = sorted(
            (h for h in heads if namespace is None or h["namespace"] == namespace),
            key=pg_memory.identity_key,
        )
        page = [h for h in held if after is None or pg_memory.identity_key(h) > after][:limit]
        return [_swept(h) for h in page]

    monkeypatch.setattr(pg_memory, "swept_heads", page)
    return asked


async def test_a_head_restored_in_the_authority_is_swept_whatever_clickhouse_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under Postgres, the sweep finds its matches in ClickHouse: after a
    Postgres-only restore ClickHouse still holds the first sweep's tombstone over the
    restored head, so a sweep issued again matches nothing there, and the head stays live
    in the authority, served again."""
    _sweep_stores(monkeypatch, _live("a", "m1", "the secret"))
    store = _Heads(monkeypatch, {"m1": json.dumps("the secret")})
    # ClickHouse holds the tombstone alone: its match finds nothing.
    assert await _sweep([]) == bs.SweepResult("p", 1, 1, False)
    assert not store.heads and store.announced == ["m1"] and store.drops == [("a", 1)]


async def test_a_sweep_whose_every_row_keeps_moving_answers_503(monkeypatch) -> None:
    store = _Heads(monkeypatch, {"m1": "a secret"})
    store.moves = {"m1": 10**6}
    with pytest.raises(AdmissionContendedError):
        await _sweep(_matched("m1"))
    assert store.announced == store.drops == [] and set(store.heads) == {"m1"}


async def test_a_contended_match_the_caller_cannot_read_is_not_answered(monkeypatch) -> None:
    """Fails when the refusal of a match the caller cannot read reaches its answer, or when
    one that was deleted changes a refusal the caller is owed: either says that such matches
    exist."""
    hidden = _matched("h1", "h2", ns="a~derived", served=0)
    store = _Heads(monkeypatch, dict.fromkeys(("m1", "h1", "h2"), "a secret"))
    store.moves = {"h1": 10**6}
    assert await _sweep([*_matched("m1"), *hidden]) == bs.SweepResult("p", 1, 1, False)
    assert set(store.heads) == {"h1"}
    assert store.announced == ["m1"] and store.drops == [("a", 1)]
    # None the caller reads landed: 503 with a hidden match deleted as without one.
    store = _Heads(monkeypatch, dict.fromkeys(("m1", "h2"), "a secret"))
    store.moves = {"m1": 10**6}
    with pytest.raises(AdmissionContendedError):
        await _sweep([*_matched("m1"), *_matched("h2", ns="a~derived", served=0)])
    assert set(store.heads) == {"m1"}


async def test_a_row_unprotected_between_two_tries_is_not_counted_as_protected(monkeypatch) -> None:
    """Fails when a row a refused try found protected, and the next one deleted, is answered
    as both, or counted once for each try."""

    counted: list[int] = []

    async def skipper(*_a: Any, counted: bool = True, **_k: Any) -> Any:
        def leaves(head: Any) -> bool:
            held = bool(getattr(head, "pinned", False))
            if held and counted:
                bs.protection_gate.count_skipped("delete")
            return held

        return leaves

    monkeypatch.setattr(bs.protection_gate, "skipper", skipper)
    monkeypatch.setattr(bs.protection_gate, "count_skipped", lambda _action, n=1: counted.append(n))
    store = _Heads(monkeypatch, {"m1": "a secret", "m2": "a secret", "m3": "a secret"})
    store.heads["m1"].pinned = store.heads["m3"].pinned = True
    unpin = store.heads["m1"]
    store.moves = {"m2": 1}
    # What moved m2 was a write of its own; m1 was unpinned in the same moment.
    store.then = {"m2": {"value_text": "a secret still"}}
    cascade = store.cascade

    async def unpinned_after(*args: Any, **kw: Any) -> Any:
        try:
            return await cascade(*args, **kw)
        except AdmissionContendedError:
            unpin.pinned = False
            raise

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", unpinned_after)
    res = await _sweep(_matched("m1", "m2", "m3"))
    assert (res.matched, res.tombstoned, res.protected) == (3, 2, 1)
    assert sum(counted) == 1  # the metric too: a try that landed nothing counts nothing


async def test_a_busy_fence_stops_the_sweep_without_a_split(monkeypatch) -> None:
    """Fails when a fence that stays held is tried again for each half of the part: every try
    waits up to the write limit. What landed before it is answered and recorded."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(6)})
    store.busy = {"m3"}
    res = await _sweep(_matched(*store.heads))
    assert store.calls == [["m0", "m1"], ["m2", "m3"]]
    assert (res.matched, res.tombstoned) == (6, 2) and res.error
    assert store.announced == ["m0", "m1"] and store.drops == [("a", 2)]


def _statement(rows: int = 0, *, postgres: bool = False) -> None:
    """One statement of the request bound, counted as its store client counts it."""
    if postgres:
        request_work.note_pg_statement(1.0)
    else:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
        )


_IDENTITY = {"org": "o", "namespace": "a", "agent": "-", "user_id": "-", "session_id": "-"}


class _Observed(NamedTuple):
    """What the caller of a sweep observes of it, or what follows from it."""

    answer: dict[str, Any]
    # The `Server-Timing` header.
    timing: str
    # The ledger row's arguments.
    args: dict[str, str]
    # The ClickHouse and Postgres statements the request counted.
    statements: tuple[int, int]
    # Whether the ledger row withholds the call's arguments (`request_work.args_withheld`).
    withheld: bool
    # The labels the request noted for its audit rows.
    labels: dict[tuple[str, str, str], list[dict[str, Any]]]
    # Whether the idempotency row reads it as one that touched a labelled row.
    touched: bool
    # The notes the response lists as `degraded` (`degradations.current`).
    degraded: list[str]


async def _requested(
    monkeypatch: pytest.MonkeyPatch, entry: str, matched: list[dict[str, Any]]
) -> _Observed:
    """`entry` (`blacklist.sweep` with pattern `p`, or `blacklist.add` of it with `sweep`)
    in an HTTP request of its own, over a store whose match query returns `matched`: what
    its caller observes of it."""
    import server.memory.app.blacklist as h
    from server.auth import authz
    from server.memory.api.models_blacklist import BlacklistAddInput, BlacklistSweepInput

    pattern = {
        "pattern_id": "p",
        "org": "o",
        "namespace": "a",
        "pattern": "secret",
        "pattern_type": "substring",
        "scope": "namespace",
    }

    async def found(*_a: Any, **_k: Any) -> dict[str, Any]:
        return dict(pattern)

    async def admitted(*_a: Any, **_k: Any) -> bool:
        return True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    rows: list[Any] = []
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: _CH(matched))
    monkeypatch.setattr(h.blacklist_repo, "find_active_pattern", found)
    monkeypatch.setattr(h.blacklist_repo, "insert_row", nothing)
    monkeypatch.setattr(h, "_bump_version", nothing)
    monkeypatch.setattr(h, "invalidate_cache", lambda _org: None)
    monkeypatch.setattr(h, "naive_utc_now_seconds", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(authz, "row_in_scope", admitted)
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    monkeypatch.setattr(ledger, "_record_write_trace", lambda _event: None)
    if entry == "sweep":
        op, call = "blacklist.sweep", BlacklistSweepInput(org="o", namespace="a", pattern_id="p")
    else:
        op, call = (
            "blacklist.add",
            BlacklistAddInput(org="o", namespace="a", pattern="secret", sweep=True),
        )
    with request_work.http_owner({}):
        bag = request_work.begin()
        degradations.begin()
        if entry == "sweep":
            out = await h.handle_blacklist_sweep(call)  # type: ignore[arg-type]
        else:
            out = await h.add(call, "p")  # type: ignore[arg-type]
        timing = server_timing_header(5, narrowed=False)
        withheld = request_work.args_withheld("o")
        touched = request_work.touched_labelled()
        degraded = degradations.current()
        ledger.emit_agent_event(
            op_name=op,
            identity=_IDENTITY,
            request_id="r-1",
            latency_ms=5,
            success=True,
            error_code="",
            raw_args=call.model_dump(),
            result=out,
        )
    (row,) = rows
    return _Observed(
        answer=out.model_dump(),
        timing=timing,
        args=row.args,
        statements=(bag.ch_statements, bag.pg_statements),
        withheld=withheld,
        labels=bag.row_labels,
        touched=touched,
        degraded=degraded,
    )


@pytest.mark.parametrize("entry", ["sweep", "add"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("reads", [False, True], ids=["none-read", "one-read"])
async def test_matches_the_caller_cannot_read_leave_nothing_it_observes(
    monkeypatch: pytest.MonkeyPatch, entry: str, postgres: bool, reads: bool
) -> None:
    """Fails when a sweep with matches its caller cannot read, labelled rows of the
    namespace's derived shadow, shows them anywhere the caller looks. Those places are the
    statements and bytes its `Server-Timing` and ledger row name (the match reads them, on
    ClickHouse in its query and under Postgres with every head of the scope, and their
    tombstones are statements of their own), the statements its request counts, which
    `cost.summary` joins by request id, and whether its removal is recorded at all. They
    are also the labels their tombstones note on the request, which would drop the call's
    arguments from its ledger row and mark its idempotency row as one that touched a
    labelled row, and the `degraded` notes of its response. Each entry point and authority
    is compared with the same sweep in a store without them, and the matches are
    tombstoned all the same."""
    read = [_SERVED] if reads else []
    hidden = _matched("h1", "h2", ns="a~derived", served=0)
    # A head a read: under Postgres the hidden matches take reads of their own.
    monkeypatch.setattr(bs, "HEAD_PAGE", 1)
    seen: list[tuple[Any, ...]] = []
    for matched in (read, [*read, *hidden]):
        # The same rows live in the authority as ClickHouse matches.
        heads = [_live(str(r["namespace"]), str(r["memory_id"]), "a secret") for r in matched]
        records = _sweep_stores(monkeypatch, *heads, postgres=postgres)
        store = _Heads(monkeypatch, dict.fromkeys((h["memory_id"] for h in heads), "a secret"))
        logged = _logged(monkeypatch)
        observed = await _requested(monkeypatch, entry, matched)
        seen.append((observed, records, store.announced, store.drops, list(logged)))
        assert not store.heads  # every match is tombstoned, those the caller cannot read too
    without, beside_hidden = seen
    assert beside_hidden == without
    observed, records, *_ = without
    swept = observed.answer["matched" if entry == "sweep" else "swept"]
    assert swept == int(reads)
    assert "ch;" not in observed.timing and "pg;" not in observed.timing
    assert not any(k.startswith(("out_ch_", "out_pg_")) for k in observed.args)
    assert (observed.withheld, observed.labels, observed.touched) == (False, {}, False)
    assert observed.degraded == []
    assert [record[0] for record in records] == ["blacklist.sweep"]


def _logged(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """The records the process logs at the root, each with whether it was handled outside
    private work, where a held record is handled once its block ends."""
    import logging

    logged: list[tuple[str, bool]] = []

    class _Kept(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged.append((record.getMessage(), diagnostics.public_diagnostics()))

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [*root.handlers, _Kept(logging.WARNING)])
    return logged


async def test_a_failure_among_the_hidden_tombstones_is_logged_once_its_work_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the failure of a tombstone of a match the caller cannot read, which runs
    as private work inside the request, is dropped, logged while that work runs, or logged
    twice: the operator reads it from the log once the work ends, and the answer is that of
    a sweep without the match."""
    store = _Heads(monkeypatch, dict.fromkeys(("m1", "h1"), "a secret"))
    store.busy = {"h1"}
    logged = _logged(monkeypatch)
    with request_work.http_owner({}):
        request_work.begin()
        res = await _sweep([_SERVED, *_matched("h1", ns="a~derived", served=0)])
    assert res == bs.SweepResult("p", 1, 1, False)
    unread = [entry for entry in logged if "the caller does not read stay" in entry[0]]
    assert len(unread) == 1 and unread[0][1] is True
    assert set(store.heads) == {"h1"}
