"""Blacklist sweep: a pattern reaches the rows written before it."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.memory.app import blacklist_sweep as bs


def test_sweep_where_mirrors_the_in_process_matcher() -> None:
    where, params = bs.sweep_where("substring", "namespace", "personal")
    assert "positionCaseInsensitiveUTF8(value, {pat:String}) > 0" in where
    assert params == {"names": ["personal", "personal~derived"]}
    assert "namespace IN {names:Array(String)}" in where and "tombstoned_at IS NULL" in where
    where_re, params_re = bs.sweep_where("regex", "org", "personal")
    assert "match(value, {pat:String})" in where_re and "namespace" not in where_re
    assert params_re == {}


class _CH:
    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail = rows, fail
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.queries.append((" ".join(sql.split()), dict(params or {})))
        if self.fail:
            raise RuntimeError("Regexp (?<=x) — lookbehind not supported")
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
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
    ):
        assert strong, "the text judged again is the current one"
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
            {"memory_id": "m1", "namespace": "a", "served": 1, "version": 1},
            {"memory_id": "m2", "namespace": "a", "served": 1, "version": 1},
            {"memory_id": "m3", "namespace": "b", "served": 1, "version": 1},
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
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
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
            {"memory_id": "m1", "namespace": "a", "served": 1, "version": 1},
            {"memory_id": "m2", "namespace": "a~derived", "served": 0, "version": 1},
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
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
    ):
        tombstoned.extend(ids)
        return [{"memory_id": mid, "version": 7} for mid in ids]

    async def fake_announce(changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    hidden = [
        {"memory_id": f"h{i}", "namespace": "a~derived", "served": 0, "version": 1}
        for i in range(4)
    ]
    read = [{"memory_id": f"m{i}", "namespace": "a", "served": 1, "version": 1} for i in range(2)]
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


_SERVED = {"memory_id": "m1", "namespace": "a", "served": 1, "version": 1}
_HIDDEN = {"memory_id": "m2", "namespace": "a~derived", "served": 0, "version": 1}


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

    async def cascade(org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False):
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
    redacted since the match, matches with a read a lagging replica may answer, or leaves
    a match because such a replica answered the read of its head."""

    def head(mid: str, version: int, text: str, redacted_at: Any = None) -> Any:
        return SimpleNamespace(
            namespace="a", memory_id=mid, version=version, value_text=text, redacted_at=redacted_at
        )

    heads = {
        # Still at the version the statement matched, whatever this process makes of its text.
        "m1": head("m1", 2, '"a"'),
        "m2": head("m2", 3, '"b"'),
        "m3": head("m3", 3, '"a secret"'),
        "m4": head("m4", 2, '"[REDACTED]"', "a time"),
        "m5": head("m5", 1, '"before the match"'),
    }
    left: list[str] = []
    sequential: list[bool] = []

    class _Matched(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            sequential.append(sequential_reads_active())
            return await super().query_all(sql, params)

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
    ):
        left.extend(mid for mid in ids if skip(heads[mid]))
        return [{"memory_id": mid, "version": 7} for mid in ids if mid not in left]

    async def fake_announce(_changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *_a, **_k: None)
    ch = _Matched(
        [{"memory_id": mid, "namespace": "a", "served": 1, "version": 2} for mid in heads]
    )
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type=pattern_type,
        scope="namespace",
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.error) == (5, 3, "")
    assert left == ["m2", "m4"] and sequential == [True]


async def test_sweep_reports_truncation_and_a_failed_regex(monkeypatch) -> None:
    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
    ):
        return [{"memory_id": mid} for mid in ids]

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    rows = [{"memory_id": f"m{i}", "namespace": "a", "served": 1, "version": 1} for i in range(4)]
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
        org, ids, *, when, namespace, update=None, ch=None, skip=None, strong=False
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
        ch=_CH([{"memory_id": "m1", "namespace": "a", "served": 1, "version": 1}]),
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


class _Tombstones:
    """The parked heads a sweep tombstones, each call with whether it was announced."""

    org = "o"

    def __init__(self) -> None:
        self.calls: list[tuple[set[tuple[str, str]], bool]] = []

    async def tombstone(self, ids, *, announced: bool = True) -> None:
        self.calls.append((ids, announced))


async def test_parked_heads_are_read_under_the_namespace_and_its_shadow(monkeypatch) -> None:
    """Fails when, under Postgres, a namespace pattern reads parked heads under the
    namespace alone: a match parked under its derived shadow, which ClickHouse keeps
    refusing and so never matches, would stay live. One the caller cannot read goes
    unannounced."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    asked: list[Any] = []

    async def parked(org, names, *, after, limit):
        asked.append(names)
        return [
            pg_memory.ParkedHead("a", 1, "m-target", "a secret"),
            pg_memory.ParkedHead("a~derived", 2, "m-shadow", "the secret again"),
            pg_memory.ParkedHead("a~derived", 3, "m-other", "nothing to see"),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=label_scope.LabelScope(targets=("a",)),
        seen=set(),
        limit=10,
    )
    assert asked == [["a", "a~derived"]]
    assert tombstones.calls == [
        ({("a", "m-target")}, True),
        ({("a~derived", "m-shadow")}, False),
    ]


async def test_a_parked_head_is_answered_for_only_when_its_labels_admit_it(monkeypatch) -> None:
    """Fails when a parked head is judged by its name alone: a target head carrying a
    removal entry the caller does not hold, or a shadow head of a label set it reads,
    would be counted and announced, or not, by the name it is stored under."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    async def parked(org, names, *, after, limit):
        return [
            pg_memory.ParkedHead("a", 1, "m-removed", "a secret", 0, ("m#0:everyone",)),
            pg_memory.ParkedHead("a~derived", 2, "m-read", "a secret", 7),
            pg_memory.ParkedHead("a", 3, "m-seen", "a secret"),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    reader = label_scope.LabelScope(
        targets=("a",), shadows={"a~derived": (7,)}, unheld={"a": ("m#0:everyone",)}
    )
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=reader,
        seen={("a", "m-seen")},
        limit=10,
    )
    assert tombstones.calls == [
        ({("a~derived", "m-read")}, True),
        ({("a", "m-removed")}, False),
    ]


async def test_a_parked_head_in_a_capped_shadow_is_judged_by_its_entries(monkeypatch) -> None:
    """Fails when a parked head is read without the entries it carries: in a shadow whose
    label sets the loader could not read whole, a head is judged by the entries the
    request holds, so one its caller reads would go unannounced and be left out of
    `swept`, where ClickHouse's leg judges the same row read. One that carries an entry
    the caller does not hold goes unannounced."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    held = "a#1"

    def label(entries: list[str]) -> int:
        return label_scope.label_identity(entries, 0)

    async def parked(org, names, *, after, limit):
        return [
            pg_memory.ParkedHead("a~derived", 1, "m-read", "a secret", label([held]), (), (held,)),
            pg_memory.ParkedHead(
                "a~derived", 2, "m-unread", "a secret", label([held, "x#1"]), (), (held, "x#1")
            ),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    reader = label_scope.LabelScope(
        targets=("a",),
        capped=frozenset({"a~derived"}),
        admit=label_scope.AdmitContext(allowed=frozenset({held})),
    )
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=reader,
        seen=set(),
        limit=10,
    )
    assert tombstones.calls == [
        ({("a~derived", "m-read")}, True),
        ({("a~derived", "m-unread")}, False),
    ]
