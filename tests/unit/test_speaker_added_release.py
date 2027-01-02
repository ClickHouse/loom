"""What a person erasure's added rows need after the saga: the release runners, which
erase a held added document once no hold covers it, or purge a repository's document
below its head, as its wait row's scope type says; the receipt, which shows a released
row with what its release applied; and Preview again of a completed erasure (`carried`),
which carries its added rows as pages with its leave-outs to the caller who administers
its every namespace.

A defect these fail on: a runner hold_waits does not find, a document still held erased,
a kept repository head purged, a clear one erased whole, a release that asks for an index
rebuild of its own or leaves the cached answers, a release judged by a saga item that may
have expired, a purge left reported done, a released row shown held or its erasure left
uncounted, a released kept head counted as erased, a status call that reads the record
past the pages its list needs or reads it for an erasure that kept no added row, a row
worded otherwise than its outcome (a clear head's by its label), a row of an unread
namespace shown or counted, a row behind a grant that could not be read shown or left out
unsaid, counts answered while a grant or the removals went unread or once the record
ended, a row whose head carried a removal the reader does not hold named or counted, a
reader served every row counted otherwise than as the step counted, a namespace the
reader's view hides named, or Preview again carrying an erasure of another org, a running
or an old one, or one whose namespaces the caller does not administer in full, each
answered otherwise than as a missing id."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.errors import ValidationError
from server.erasure.app import hold_waits, speaker_added
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import added_rows as ar
from server.erasure.domain.scope_sentences import ADDED_NAMESPACES_LABEL
from server.erasure.store import hold_waits as waits_store
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import speaker_items
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from tests.unit import speaker_world as sw
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS, ERASURE = sw.ORG, sw.NS, sw.ERASURE_ID
HELD, WIKI, README = "drive://acme/held", "wiki://acme/ana", "repo-doc:r1:README.md"
NOTES = "repo-doc:r1:NOTES.md"


class _Release:
    """The stores a release reads and writes, as a test sets them. The saga's items are
    never read: they may have expired before the hold ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, still_held: set[str]) -> None:
        self.erased: list[str] = []
        self.purged_below: list[str] = []
        self.left_by_purge: list[str] = []
        self.caches_dropped: list[str] = []

        async def held_set(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {u: ("H-1",) for u in still_held})

        async def held_documents(org: str, ns: str, uris: list[str], *, held: HeldSet) -> Any:
            return {u: ("H-1",) for u in uris if u in still_held}

        async def items(*a: Any, **kw: Any) -> Any:
            raise AssertionError("a release reads no saga item")

        async def erase(org: str, ns: str, uris: Any, erasure_id: str, held: Any) -> None:
            self.erased += list(uris)

        async def version_heads(org: str, ns: str, uris: Any) -> Any:
            return {u: 7 for u in uris}

        async def purge_older(org: str, ns: str, heads: Any, **kw: Any) -> Any:
            self.purged_below += sorted(heads)
            return type("Res", (), {"left": list(self.left_by_purge)})()

        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(speaker_items, "values", items)
        monkeypatch.setattr(speaker_added, "_erase", erase)
        monkeypatch.setattr(docs, "version_heads", version_heads)
        monkeypatch.setattr(docs, "purge_older_versions", purge_older)

        async def drop_answer_caches(org: str, namespaces: Any) -> None:
            self.caches_dropped += sorted(namespaces)

        def rebuild(ns: str) -> None:
            raise AssertionError("a release asks for no index rebuild of its own")

        monkeypatch.setattr(saga, "drop_answer_caches", drop_answer_caches)
        monkeypatch.setattr(hold_waits, "note_index_due", rebuild)


async def _left(scope_type: str, *uris: str) -> list[str]:
    """What the runner of `scope_type`'s wait rows leaves waiting of `uris`."""
    runner = hold_waits.RELEASE_RUNNERS[scope_type]
    try:
        await runner.run(ORG, NS, list(uris), erasure_id=ERASURE, rows=[])
    except hold_waits.ReleaseLeft as e:
        return sorted(e.left)
    return []


def test_each_runner_is_registered_under_its_wait() -> None:
    assert hold_waits.RELEASE_RUNNERS[speaker_added.WAIT].run is speaker_added.release_erase
    below = hold_waits.RELEASE_RUNNERS[speaker_added.WAIT_BELOW].run
    assert below is speaker_added.release_below
    assert "server.erasure.app.speaker_added" in hold_waits.RUNNER_MODULES


async def test_a_released_document_goes_and_one_still_held_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = _Release(monkeypatch, still_held={HELD})
    assert await _left(speaker_added.WAIT, HELD, WIKI) == [HELD]
    assert stores.erased == [WIKI]
    # A repository's document keeps its head, a clear one too: only the versions below go.
    assert await _left(speaker_added.WAIT_BELOW, README, NOTES) == []
    assert stores.purged_below == [NOTES, README] and stores.erased == [WIKI]
    # Each release that changed a document drops the namespace's cached answers; the
    # purges ask for the vector purge, and a rebuild would count the kept heads' vectors.
    assert stores.caches_dropped == [NS, NS]


async def test_a_repository_document_keeps_its_head_with_its_saga_items_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait row's scope type says what its release does: with no saga item left to
    read, a kept head is still purged below and never erased whole."""
    stores = _Release(monkeypatch, still_held=set())
    assert await _left(speaker_added.WAIT_BELOW, README) == []
    assert (stores.erased, stores.purged_below) == ([], [README])


async def test_a_purge_that_leaves_rows_keeps_them_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _Release(monkeypatch, still_held=set())
    stores.left_by_purge = [README]
    assert await _left(speaker_added.WAIT_BELOW, README) == [README]

    async def unfinished(*a: Any, **kw: Any) -> None:
        raise saga.SpeakerPurgeIncomplete("waits")

    monkeypatch.setattr(speaker_added, "_erase", unfinished)
    assert await _left(speaker_added.WAIT, HELD, WIKI) == [HELD, WIKI]


# ---------------------------------------------------------------- The receipt


def _recorded(
    monkeypatch: pytest.MonkeyPatch,
    recorded: list[tuple[str, str, dict[str, Any]]],
    *,
    done: frozenset[tuple[str, str]] = frozenset(),
) -> list[Any]:
    """The step's items as the receipt reads them, a page in (namespace, key) order of
    every namespace or of those asked, their count by namespace, recorded removals and
    the fields asked, and their values by key, and `done`, the held ones whose release
    ran. Answers where each page read started."""
    items = sorted((ns, key, json.dumps(v)) for ns, key, v in recorded)
    starts: list[Any] = []

    async def items_page(
        org: str, erasure_id: str, kind: str, after: Any, limit: int, *, namespaces: Any = None
    ) -> Any:
        assert (erasure_id, kind) == (ERASURE, speaker_added.ITEM)
        if namespaces is not None and not namespaces:
            return []
        starts.append(after)
        rest = [
            (kind, ns, key, v)
            for ns, key, v in items
            if (after is None or (ns, key) > after) and (namespaces is None or ns in namespaces)
        ]
        return rest[:limit]

    async def counts_by_entries(
        org: str, erasure_id: str, kind: str, field: str, by: Any = (), **kw: Any
    ) -> Any:
        assert (erasure_id, kind) == (ERASURE, speaker_added.ITEM)
        groups: dict[tuple[str, tuple[str, ...], tuple[str, ...]], int] = {}
        for ns, _key, raw in items:
            v = json.loads(raw)
            at = (ns, tuple(v.get(field) or ()), tuple(str(v.get(b) or "") for b in by))
            groups[at] = groups.get(at, 0) + 1
        return [(*at, n) for at, n in sorted(groups.items())]

    async def values(org: str, erasure_id: str, kind: str, ns: str, keys: Any, **kw: Any) -> Any:
        return {key: v for n, key, v in items if n == ns and key in keys}

    async def done_addresses(org: str, erasure_id: str, scope_types: Any, **kw: Any) -> Any:
        assert tuple(scope_types) == (speaker_added.WAIT, speaker_added.WAIT_BELOW)
        out: dict[str, list[str]] = {}
        for ns, uri in sorted(done):
            out.setdefault(ns, []).append(uri)
        return out

    async def stored_rows(org: str, ns: str, erasure_id: str, uris: Any) -> Any:
        return {u: {"state": hold_waits.DONE} for u in uris if (ns, u) in done}

    monkeypatch.setattr(speaker_items, "items_page", items_page)
    monkeypatch.setattr(speaker_items, "counts_by_entries", counts_by_entries)
    monkeypatch.setattr(speaker_items, "values", values)
    monkeypatch.setattr(waits_store, "done_addresses", done_addresses)
    monkeypatch.setattr(waits_store, "stored_rows", stored_rows)
    return starts


async def test_the_receipt_shows_a_released_row_with_what_its_release_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def held(released: str, **extra: Any) -> dict[str, Any]:
        return {"kind": "document", "outcome": "held", "released": released, **extra}

    recorded = [
        (NS, HELD, held("erased", label="erased_whole", source="drive")),
        (NS, README, held("head_kept", label="head_kept", repo_file=True)),
        (NS, WIKI, held("erased", label="erased_whole")),
        (NS, NOTES, {"kind": "document", "label": "head_clear", "outcome": "erased"}),
        (
            "hr",
            "drive://hr/plan",
            {"kind": "document", "label": "erased_whole", "outcome": "erased"},
        ),
    ]

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return ns != "hr"

    # WIKI's hold still holds it.
    _recorded(monkeypatch, recorded, done=frozenset({(NS, HELD), (NS, README)}))
    monkeypatch.setattr(authz, "row_reach", row_reach)
    fields = await speaker_added.status_fields(ORG, ERASURE, {"added_erased_document": 2})
    assert [(r["key"], r["outcome"], r["words"]) for r in fields.rows] == [
        (HELD, "erased", "erased with every version"),
        # Recorded erased while its current text stays: worded by its label.
        (NOTES, "erased", ar.LABEL_WORDS["head_clear"]),
        (README, "head_kept", "current text kept, versions below it purged"),
        (WIKI, "held", "on legal hold: left until the hold is released"),
    ]
    assert fields.rows[0]["source"] == "drive"
    assert fields.rows[2]["follow_up"] == ar.FOLLOW_UP_LINE
    # The one the step erased that the reader reads, and the one a release erased; the
    # clear head's count is the step's, a released head kept is no erased document, and
    # the row of a namespace the reader does not read is neither listed nor counted.
    assert fields.erased == {"document": 2, "memory": 0} and fields.total == 4


async def test_the_receipt_reads_the_record_only_as_far_as_its_list_reaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A status call reads one page when the caller is shown the list's every row, and
    counts the rows the caller is shown, however many pages the record holds; it reads
    no row of a namespace the caller does not read, and reads past a page whose rows
    carry a removal the caller does not hold."""
    removal = "finance#0:default_label"
    erased: dict[str, Any] = {"kind": "document", "label": "erased_whole", "outcome": "erased"}
    recorded = [(ns, f"drive://{ns}/{i}", erased) for ns in ("eng", "hr") for i in range(3)]
    recorded += [
        ("ops", f"drive://ops/{i}", {**erased, "reach_removed": [removal]}) for i in (0, 1)
    ]
    recorded.append(("ops", "drive://ops/2", erased))

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return ns in reads

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"ops": (removal,)})

    monkeypatch.setattr(speaker_added, "BATCH", 2)
    monkeypatch.setattr(ar, "ADDED_LISTED", 2)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", unheld)
    starts = _recorded(monkeypatch, recorded)
    counts = {"added_erased_document": 9}
    reads = {"eng", "hr", "ops"}
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [r["key"] for r in fields.rows] == ["drive://eng/0", "drive://eng/1"]
    assert (starts, fields.total) == ([None], 7)
    starts.clear()
    reads = {"hr"}
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [r["key"] for r in fields.rows] == ["drive://hr/0", "drive://hr/1"]
    assert (starts, fields.total, fields.erased) == ([None], 3, {"document": 3, "memory": 0})
    starts.clear()
    reads = {"ops"}
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [r["key"] for r in fields.rows] == ["drive://ops/2"]
    assert (len(starts), fields.total, fields.erased) == (2, 1, {"document": 1, "memory": 0})


async def test_the_released_wait_rows_are_read_by_erasure_scope_type_and_state() -> None:
    class _Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            self.calls.append((sql, params))
            return [
                {"namespace": NS, "source_uri": HELD},
                {"namespace": NS, "source_uri": README},
                {"namespace": "hr", "source_uri": WIKI},
            ]

    client: Any = _Client()
    scope_types = (speaker_added.WAIT, speaker_added.WAIT_BELOW)
    out = await waits_store.done_addresses(ORG, ERASURE, scope_types, ch=client)
    assert out == {NS: [HELD, README], "hr": [WIKI]}
    [(sql, params)] = client.calls
    assert "erasure_id = {eid:UUID}" in sql and "scope_type IN {types:Array(String)}" in sql
    assert "state = 'done'" in sql
    assert params == {"org": ORG, "eid": ERASURE, "types": list(scope_types)}


async def test_the_receipt_names_no_row_the_readers_label_scope_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose head carried a removal the reader does not hold is left out of the
    receipt's list, as a read of its key answers it missing, and of its counts."""
    removal, plan, memory = "finance#0:default_label", "drive://acme/plan", "m-1"

    def erased(kind: str, *removed: str) -> dict[str, Any]:
        value = {"kind": kind, "label": "erased_whole", "outcome": "erased"}
        return {**value, "reach_removed": list(removed)}

    recorded = [
        (NS, plan, erased("document")),
        (NS, WIKI, erased("document", removal)),
        (NS, memory, erased("memory", removal)),
    ]

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    counts = {"added_erased_document": 2, "added_erased_memory": 1}
    _recorded(monkeypatch, recorded)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", unheld)
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [r["key"] for r in fields.rows] == [plan]
    assert (fields.total, fields.erased) == (1, {"document": 1, "memory": 0})
    # A reader who holds the removal is shown and counted every row.
    monkeypatch.setattr(label_scope, "_loader", None)
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [r["key"] for r in fields.rows] == [plan, memory, WIKI]
    assert (fields.total, fields.erased) == (3, {"document": 2, "memory": 1})


async def test_the_receipt_says_when_a_grant_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of a namespace whose grant could not be read is left out of the receipt's
    list, as one of a namespace the reader does not read; the counts, which could not be
    judged whole, are withheld, and the receipt's `degraded` notes say so."""
    from server.observability import degradations

    recorded = [
        (NS, WIKI, {"kind": "document", "label": "erased_whole", "outcome": "erased"}),
        ("vault", HELD, {"kind": "document", "label": "erased_whole", "outcome": "erased"}),
    ]

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return None if ns == "vault" else True

    _recorded(monkeypatch, recorded)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", None)
    with degradations.scoped():
        fields = await speaker_added.status_fields(ORG, ERASURE, {"added_erased_document": 2})
        notes = degradations.current()
    assert [r["key"] for r in fields.rows] == [WIKI]
    assert (fields.total, fields.erased) == (None, None)
    assert any("added_rows_unchecked" in n for n in notes)
    assert any("added_counts_withheld" in n for n in notes)


async def test_the_receipt_withholds_its_counts_while_the_removals_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removals that could not be read hide every row carrying one from the list, and
    the counts, which a reader holding them would be told more of, are withheld with a
    note, never counted from the rows left."""
    from server.observability import degradations

    removal = "finance#0:default_label"
    erased: dict[str, Any] = {"kind": "document", "label": "erased_whole", "outcome": "erased"}
    recorded = [(NS, WIKI, erased), (NS, HELD, {**erased, "reach_removed": [removal]})]

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    async def unread(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets, summary_unread=True, removals_unverified=True
        )

    _recorded(monkeypatch, recorded)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", unread)
    with degradations.scoped():
        fields = await speaker_added.status_fields(ORG, ERASURE, {"added_erased_document": 2})
        notes = degradations.current()
    assert [r["key"] for r in fields.rows] == [WIKI]
    assert (fields.total, fields.erased) == (None, None)
    assert any("added_counts_withheld" in n for n in notes)


async def test_a_reader_served_every_row_is_counted_as_the_step_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader shown every recorded row, an org-wide admin who reads every namespace and
    holds every removal, is counted every row and the step's erased rows by kind with
    those a release erased, as the step and the release counted them."""
    removal = "finance#0:default_label"

    def row(kind: str, outcome: str, **extra: Any) -> dict[str, Any]:
        return {"kind": kind, "label": "erased_whole", "outcome": outcome, **extra}

    recorded = [
        (NS, HELD, row("document", "held", released="erased")),
        (NS, WIKI, row("document", "erased", reach_removed=[removal])),
        (NS, "m-1", row("memory", "already_removed")),
        ("hr", "drive://hr/plan", row("document", "already_removed")),
        ("hr", README, row("document", "head_kept", label="head_kept", repo_file=True)),
        ("ops", "wiki://ops/ana", row("document", "units_removed", label="matched_item")),
    ]
    counts = {
        "added_erased_document": 2,
        "added_erased_memory": 1,
        "added_units_removed": 1,
        "added_head_kept": 1,
    }

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    _recorded(monkeypatch, recorded, done=frozenset({(NS, HELD)}))
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", None)
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert fields.total == len(recorded) == len(fields.rows)
    assert fields.erased == {"document": 2 + 1, "memory": 1}


async def test_a_record_past_its_ttl_is_counted_no_more_than_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the saga's record no longer holds the rows the step counted (its items end
    90 days after the request), no count can be judged row by row: both are withheld
    rather than answered from the step's counts of rows the reader may not read, or from
    the part of the record left."""

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    erased = {"kind": "document", "label": "erased_whole", "outcome": "erased"}
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", None)
    for left in ([], [(NS, WIKI, erased)]):
        _recorded(monkeypatch, left)
        fields = await speaker_added.status_fields(ORG, ERASURE, {"added_erased_document": 2})
        assert [r["key"] for r in fields.rows] == [k for _ns, k, _v in left]
        assert (fields.total, fields.erased) == (None, None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_receipt_counts_the_rows_it_may_list_on_either_authority(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The record is read in ClickHouse, which every write reaches, on either authority,
    and a released row's value in both stores under Postgres: the reader of one namespace
    who lacks a removal is listed and counted the same rows on both."""
    from server.core import pg

    removal = "finance#0:default_label"

    def row(outcome: str, kind: str = "document", **extra: Any) -> dict[str, Any]:
        return {"kind": kind, "label": "erased_whole", "outcome": outcome, **extra}

    recorded = [
        (NS, HELD, row("held", released="erased")),
        (NS, WIKI, row("erased")),
        (NS, "m-1", row("erased", "memory", reach_removed=[removal])),
        ("hr", "drive://hr/plan", row("erased")),
    ]
    local = LocalCH(
        ddl("speaker_erasure_items"),
        *(
            f"INSERT INTO {speaker_items.TABLE} (org, erasure_id, kind, namespace, key, value,"
            f" requested_at, version) VALUES ('{ORG}', '{ERASURE}', '{speaker_added.ITEM}',"
            f" '{ns}', '{key}', '{speaker_items.dumps(v)}', now(), 1)"
            for ns, key, v in recorded
        ),
    )

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        _org, _eid, kind, ns, keys = args
        return [
            {"key": k, "value": speaker_items.dumps(v)}
            for n, k, v in recorded
            if (kind, n) == (speaker_added.ITEM, ns) and k in keys
        ]

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return ns == NS

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    async def done_addresses(org: str, erasure_id: str, scope_types: Any, **kw: Any) -> Any:
        return {NS: [HELD]}

    async def stored_rows(org: str, ns: str, erasure_id: str, uris: Any) -> Any:
        return {u: {"state": hold_waits.DONE} for u in uris if (ns, u) == (NS, HELD)}

    monkeypatch.setattr(speaker_items, "_default_client", lambda: local)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(waits_store, "done_addresses", done_addresses)
    monkeypatch.setattr(waits_store, "stored_rows", stored_rows)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", unheld)
    counts = {"added_erased_document": 2, "added_erased_memory": 1}
    fields = await speaker_added.status_fields(ORG, ERASURE, counts)
    assert [(r["key"], r["outcome"]) for r in fields.rows] == [
        (HELD, "erased"),
        (WIKI, "erased"),
    ]
    assert (fields.total, fields.erased) == (2, {"document": 2, "memory": 0})


async def test_the_receipt_names_the_added_namespaces_only_as_the_readers_view_shows_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace the reader's view hides stays unnamed, and a reader with no view names
    none: the view is the one the status read judged the reader by, so a view that
    cannot be read refuses the receipt before its fields are set."""
    from server.auth.jwt import AuthInfo
    from server.auth.org_view import OrgWideView
    from server.erasure.api.erasure import ErasureStatusOutput
    from server.erasure.app import handlers
    from server.erasure.domain import scopes
    from server.operations.base import Role

    reader = AuthInfo(
        subject="dana@acme.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    stored = scopes.hash_speaker_scope(
        ORG,
        scopes.parse_speaker_scope(json.dumps(sw.request(preview_id=sw.PREVIEW_ID))),
        preview_sha256="",
        narrowed={},
        decisions_reach="org",
        added_namespaces=["ops", "vault"],
        added_sha256="a" * 64,
    )
    scope = scopes.parse_speaker_scope(stored)

    async def status_fields(org: str, erasure_id: str, counts: Any) -> Any:
        return speaker_added.AddedFields(rows=[], total=0, erased={})

    async def added(auth: AuthInfo | None, view: OrgWideView | None) -> list[str] | None:
        out = ErasureStatusOutput(found=True, erasure_id=ERASURE)
        await handlers._set_added_fields(out, ORG, scope, handlers._shown_by(auth, view), {})
        assert out.added_namespaces_label == ADDED_NAMESPACES_LABEL
        return out.added_namespaces

    monkeypatch.setattr(speaker_added, "status_fields", status_fields)
    assert await added(reader, OrgWideView(frozenset({"vault"}), None)) == ["ops"]
    assert await added(None, None) == ["ops", "vault"]
    assert await added(reader, None) == []


async def test_a_receipt_that_changed_no_added_row_reads_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scope with no `added_sha256` (a person erasure that kept no added row, or one
    from before them) recorded none: its status reads nothing and answers none."""
    from server.erasure.api.erasure import ErasureStatusOutput
    from server.erasure.app import handlers
    from server.erasure.domain import scopes

    async def status_fields(*a: Any) -> Any:
        raise AssertionError("a receipt with no kept added row reads no record")

    monkeypatch.setattr(speaker_added, "status_fields", status_fields)
    scope = scopes.parse_speaker_scope(json.dumps(sw.request(preview_id=sw.PREVIEW_ID)))
    for kept in (scope, None):
        out = ErasureStatusOutput(found=True, erasure_id=ERASURE)
        await handlers._set_added_fields(out, ORG, kept, lambda ns: True, {})
        assert (out.added_rows, out.added_rows_total, out.added_namespaces) == ([], 0, [])
        assert out.added_erased == {"document": 0, "memory": 0}


# ---------------------------------------------------------------- Preview again


def _ledger_row(**over: Any) -> dict[str, Any]:
    scope = json.loads(sw.stored(sw.request(preview_id=sw.PREVIEW_ID)))
    scope["added_left_out"] = ["wiki/notes/b.md"]
    return {
        "org": ORG,
        "scope_type": "speaker",
        "status": "completed",
        "requested_at": naive_utc_now() - timedelta(days=3),
        "scope_value": json.dumps(scope),
        **over,
    }


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"row": _ledger_row(), "admin": {NS}}

    async def fetch(erasure_id: str) -> dict[str, Any] | None:
        return state["row"] if erasure_id == ERASURE else None

    async def in_scope(org: str, ns: str, role: Any, **_: Any) -> bool:
        return ns in state["admin"]

    copy = [
        (speaker_items.PREVIEW_ADDED, "wiki", "notes/a.md", json.dumps({"kind": "document"})),
        (speaker_items.PREVIEW_ADDED, "wiki", "notes/b.md", json.dumps({"kind": "document"})),
        (speaker_items.PREVIEW_ADDED, NS, "m-1", json.dumps({"kind": "memory"})),
    ]

    async def items_page(org: str, erasure_id: str, kind: str, after: Any, limit: int) -> Any:
        assert (erasure_id, kind) == (ERASURE, speaker_items.PREVIEW_ADDED)
        return copy if after is None else []

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(authz, "row_in_scope", in_scope)
    monkeypatch.setattr(speaker_items, "items_page", items_page)
    return state


async def test_preview_again_carries_the_added_rows_and_their_leave_outs(
    ledger: dict[str, Any],
) -> None:
    carried = await speaker_added.carried(ORG, ERASURE, None, ar.MAX_ADDED_PAGES)
    assert [p.model_dump(exclude_defaults=True) for p in carried.pages] == [
        {"namespace": "wiki", "documents": ["notes/a.md", "notes/b.md"]},
        {"namespace": NS, "memories": ["m-1"]},
    ]
    assert carried.left_out == ("wiki/notes/b.md",)
    assert (carried.after, carried.more) == ((NS, "m-1"), False)
    # A call with room for one page stops before the row that would start a second.
    first = await speaker_added.carried(ORG, ERASURE, None, 1)
    assert [p.model_dump(exclude_defaults=True) for p in first.pages] == [
        {"namespace": "wiki", "documents": ["notes/a.md", "notes/b.md"]}
    ]
    assert (first.after, first.more) == (("wiki", "notes/b.md"), True)


@pytest.mark.parametrize(
    "case",
    [
        {"erasure": "e-unknown"},
        {"row": {"org": "other"}},
        {"row": {"status": "in_progress"}},
        {"row": {"scope_type": "user_id"}},
        {"row": {"requested_at": naive_utc_now() - timedelta(days=89)}},
        {"admin": set()},
    ],
    ids=["unknown", "another org", "running", "not a person", "89 days old", "not admin"],
)
async def test_an_erasure_preview_again_cannot_carry_answers_as_missing(
    ledger: dict[str, Any], case: dict[str, Any]
) -> None:
    ledger["row"] = _ledger_row(**case.get("row", {}))
    ledger["admin"] = case.get("admin", ledger["admin"])
    with pytest.raises(ValidationError) as e:
        await speaker_added.carried(ORG, case.get("erasure", ERASURE), None, ar.MAX_ADDED_PAGES)
    assert e.value.extra["reason"] == "erasure_not_found"
