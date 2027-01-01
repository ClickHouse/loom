"""The cascade's decide table (`server.memory.domain.lineage.decide`, rules R0-R13 of
docs/architecture/decision-lineage.md): one case per rule, standing rows that are not
served, refused edges, and own and earlier incarnations' edges."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.domain.removals import TERMS_CAUSES
from server.memory.domain import lineage
from server.memory.domain.lineage import DECIDABLE_STATUSES, EdgeView, HeadView, Verdict, decide

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
M = "00000000-0000-0000-0000-0000000000a1"
EARLIER = "00000000-0000-0000-0000-0000000000a0"
CASCADE = "decision_cascade:deleted"
PRIVACY = "decision_cascade:privacy:retention"


def head(**over: object) -> HeadView:
    base: dict[str, object] = dict(
        served=True,
        tombstoned=False,
        rejected=False,
        trace="",
        version=7,
        memory_id=M,
        other_writer=False,
    )
    base.update(over)
    return HeadView(**base)  # type: ignore[arg-type]


def edge(**over: object) -> EdgeView:
    base: dict[str, object] = dict(
        state="live",
        cause="",
        kept_by="",
        changed_at=None,
        judged_version=7,
        doc_live=True,
        doc_cause="",
        memory_id=M,
    )
    base.update(over)
    return EdgeView(**base)  # type: ignore[arg-type]


GONE = {"doc_live": False, "doc_cause": "deleted"}
GONE_PRIVATE = {"doc_live": False, "doc_cause": "retention"}
TERMS = TERMS_CAUSES[0]


def verdict(h: HeadView | None, edges: list[EdgeView], frozen: str = "") -> Verdict:
    return decide(head=h, frozen=frozen, edges=edges, now=NOW)


def test_decidable_statuses_are_the_served_ones() -> None:
    from server.memory.domain import temporal_sql

    assert DECIDABLE_STATUSES == ("active", "conflicted", "proposed")
    assert tuple(temporal_sql.SERVED_STATUSES) != DECIDABLE_STATUSES


def test_the_window_cause_is_a_providers_terms() -> None:
    """Fails when the cause the extractor's retire step stamps on the edges of a row resting
    on a rolling copy is no terms cause: the cascade would keep a row a person stood behind
    for it, and leave what was derived from it."""
    assert lineage.WINDOW_CAUSE in TERMS_CAUSES


@pytest.mark.parametrize(
    ("name", "h", "edges", "frozen", "want"),
    [
        # R0: a row marked wrong decides by its rejection.
        (
            "R0 purge",
            head(served=False, rejected=True),
            [edge(state="refused", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "R0 stays",
            head(served=False, rejected=True, version=7),
            [edge(state="refused", **GONE)],
            "",
            Verdict("none"),
        ),
        # R1, R2: no head.
        (
            "R1",
            None,
            [edge(cause="retention", memory_id=EARLIER)],
            "",
            Verdict("delete", "retention"),
        ),
        ("R2", None, [edge(**GONE)], "", Verdict("drop")),
        # R2p: a tombstoned head, marked.
        (
            "R2p",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(cause="retention")],
            "",
            Verdict("delete", "retention"),
        ),
        # R3, R3r: the cascade's tombstone, every document live again.
        (
            "R3",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("revive", "deleted"),
        ),
        (
            "R3r",
            head(served=False, tombstoned=True, trace=CASCADE, other_writer=True),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("none"),
        ),
        (
            "R3 too late",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=15))],
            "",
            Verdict("none"),
        ),
        # A privacy tombstone is never revived.
        (
            "no revive of a privacy tombstone",
            head(served=False, tombstoned=True, trace=PRIVACY),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            "",
            Verdict("none"),
        ),
        # R3p: a retired row whose document was then removed for privacy.
        (
            "R3p",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "R3p person tombstone",
            head(served=False, tombstoned=True, trace="memory.delete"),
            [edge(state="kept", kept_by="pinned", **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        # R4: a writer's own tombstone drops the live edges.
        (
            "R4",
            head(served=False, tombstoned=True, trace="memory.delete"),
            [edge(**GONE)],
            "",
            Verdict("drop"),
        ),
        # R4w: a row resting on a rolling copy keeps its edges, retired, so the rolling leg
        # still stamps them when the copy's range comes due; R2p then deletes it.
        (
            "R4w",
            head(served=False, tombstoned=True, trace="memory.delete", windowed=True),
            [edge(**GONE)],
            "",
            Verdict("retire", "deleted", memory_write=False),
        ),
        (
            "R4w beside a live document",
            head(served=False, tombstoned=True, trace="memory.delete", windowed=True),
            [edge(), edge(**GONE)],
            "",
            Verdict("retire", "deleted", memory_write=False),
        ),
        (
            "R4w with every document live",
            head(served=False, tombstoned=True, trace="memory.delete", windowed=True),
            [edge()],
            "",
            Verdict("retire", "", memory_write=False),
        ),
        (
            "R4w stamped",
            head(served=False, tombstoned=True, trace="memory.delete", windowed=True),
            [edge(state="retired", cause=TERMS, **GONE)],
            "",
            Verdict("delete", TERMS),
        ),
        (
            "R4 windowed with no live edge",
            head(served=False, tombstoned=True, trace="memory.delete", windowed=True),
            [edge(state="kept", kept_by="pinned", **GONE)],
            "",
            Verdict("drop"),
        ),
        # R5: a retire stopped between its tombstone and its edge write.
        (
            "R5",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(**GONE)],
            "",
            Verdict("retire", "deleted", memory_write=False),
        ),
        (
            "R5 done",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", **GONE)],
            "",
            Verdict("none"),
        ),
        # R8-R13: a served head. A person's restore writes no edge, so it leaves every own
        # edge `retired` as R10 left them, and R8 keeps the row while an own document is
        # gone, with no mark, so the first pass writes the restore on the edges.
        (
            "R8 keeps the restore its retired edges mark while every document is gone",
            head(),
            [edge(state="retired", cause="deleted", **GONE)],
            "",
            Verdict("keep", "deleted", "restored"),
        ),
        (
            "R8 keeps the restore its retired edges mark with one document back and no mark",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(state="retired", cause="deleted"),
            ],
            "",
            Verdict("keep", "deleted", "restored"),
        ),
        # A document restore cut short between the row and its edges stamped them first.
        (
            "R12 once a document restore's stamp is on a retired edge, one document back",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(state="retired", cause="deleted", kept_by="document"),
            ],
            "",
            Verdict("none"),
        ),
        (
            "R10 once a document restore's stamp is on a retired edge, every document gone",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(state="retired", cause="deleted", kept_by="document", **GONE),
            ],
            "",
            Verdict("retire", "deleted"),
        ),
        ("R8", head(), [edge(**GONE)], "pinned", Verdict("keep", "deleted", "pinned")),
        # A pin after a person's restore keeps the restore the edge records.
        (
            "R8 keeps a restore under a later pin",
            head(),
            [edge(state="kept", cause="deleted", kept_by="restored", **GONE)],
            "pinned",
            Verdict("keep", "deleted", "restored"),
        ),
        (
            "R8 keep wins over privacy",
            head(),
            [edge(**GONE_PRIVATE)],
            "pinned",
            Verdict("keep", "retention", "pinned"),
        ),
        ("R9", head(), [edge(**GONE_PRIVATE)], "", Verdict("delete", "retention")),
        ("R9 marked", head(), [edge(cause="retention")], "", Verdict("delete", "retention")),
        ("R10", head(), [edge(**GONE)], "", Verdict("retire", "deleted")),
        ("R10 one of two live", head(), [edge(**GONE), edge(doc_live=True)], "", Verdict("none")),
        ("R11", head(), [edge(state="kept", kept_by="pinned")], "", Verdict("release")),
        # A person's restore freezes the row only while an own document is gone.
        (
            "R11 ends a restore's freeze",
            head(),
            [edge(state="kept", cause="deleted", kept_by="restored")],
            "restored",
            Verdict("release"),
        ),
        (
            "R9 once a restore's documents are back under the mark",
            head(),
            [
                edge(state="kept", cause="retention", kept_by="restored"),
                edge(
                    state="kept", cause="retention", kept_by="restored", memory_id=EARLIER, **GONE
                ),
            ],
            "restored",
            Verdict("delete", "retention"),
        ),
        # With every own document back, the row's own reason keeps it, not the restore.
        (
            "R8 by a pin once a restore's documents are back under the mark",
            head(),
            [
                edge(state="kept", cause="retention", kept_by="restored"),
                edge(
                    state="kept", cause="retention", kept_by="restored", memory_id=EARLIER, **GONE
                ),
            ],
            "pinned",
            Verdict("keep", "retention", "pinned"),
        ),
        # A person's restore after a retire, one document back since with no document
        # restore: every own edge stays `retired` until a pass, and the restore they mark
        # keeps the row under the mark too, with or without a reason on the row.
        (
            "R8 keeps the restore its retired edges mark over a pin",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(state="retired", cause="deleted"),
                edge(cause="retention", memory_id=EARLIER, **GONE),
            ],
            "pinned",
            Verdict("keep", "retention", "restored"),
        ),
        (
            "R8 keeps the restore its retired edges mark with no reason on the row",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(state="retired", cause="deleted"),
                edge(cause="retention", memory_id=EARLIER, **GONE),
            ],
            "",
            Verdict("keep", "retention", "restored"),
        ),
        # A document's restore brings the row back and turns that document's edge live, so
        # the own edges left `retired` mark no person's restore. A person's restore leaves
        # no such state: a document's restore leaves a row served already, and the first
        # pass after a person's restore writes its edges `kept` for it.
        (
            "R9 once a document's restore brought the row back under the mark",
            head(),
            [
                edge(state="retired", cause="deleted", **GONE),
                edge(),
                edge(cause="retention", memory_id=EARLIER, **GONE),
            ],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "R10 once the document a restore brought the row back from is gone again",
            head(),
            [edge(state="retired", cause="deleted", **GONE), edge(**GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "R8 while one of a restore's documents is gone",
            head(),
            [
                edge(state="kept", cause="retention", kept_by="restored"),
                edge(state="kept", cause="retention", kept_by="restored", **GONE),
                edge(state="kept", cause="retention", kept_by="pinned", memory_id=EARLIER, **GONE),
            ],
            "restored",
            Verdict("keep", "retention", "restored"),
        ),
        # A provider's terms keep no row: R8 does not apply, so R9 purges it.
        (
            "R9 under the terms over a pin",
            head(),
            [edge(cause=TERMS)],
            "pinned",
            Verdict("delete", TERMS),
        ),
        (
            "R9 under the terms over a confirmed row whose document is gone",
            head(),
            [edge(state="kept", cause=TERMS, kept_by="pinned", doc_live=False, doc_cause=TERMS)],
            "pinned",
            Verdict("delete", TERMS),
        ),
        (
            "R9 under the terms over a restore",
            head(),
            [edge(state="retired", cause="deleted", **GONE), edge(cause=TERMS)],
            "restored",
            Verdict("delete", TERMS),
        ),
        # The terms decide whatever other privacy cause an edge before them names.
        (
            "R9 under the terms behind another privacy cause",
            head(),
            [edge(doc_live=False, doc_cause="optout"), edge(cause=TERMS)],
            "pinned",
            Verdict("delete", TERMS),
        ),
        ("R13", head(), [edge()], "", Verdict("none")),
        ("R13 unjudged", head(), [edge(judged_version=0)], "", Verdict("none")),
        # A proposed head is served: R8-R10 decide it.
        ("proposed", head(), [edge(**GONE)], "", Verdict("retire", "deleted")),
    ],
)
def test_the_decide_table(
    name: str, h: HeadView | None, edges: list[EdgeView], frozen: str, want: Verdict
) -> None:
    assert verdict(h, edges, frozen) == want, name


@pytest.mark.parametrize(
    ("name", "h", "edges", "want"),
    [
        ("a", head(served=False), [edge(**GONE_PRIVATE)], Verdict("delete", "retention")),
        ("b", head(served=False), [edge(cause="erasure")], Verdict("delete", "erasure")),
        ("c", head(served=False, version=7), [edge(judged_version=0, **GONE)], Verdict("judge")),
        ("d", head(served=False, version=7), [edge(judged_version=7, **GONE)], Verdict("none")),
        ("e", head(served=False), [edge(state="kept", kept_by="pinned")], Verdict("release")),
        ("f", head(served=False, rejected=True), [edge(judged_version=0)], Verdict("judge")),
        ("g", head(served=False, rejected=True), [edge(judged_version=7)], Verdict("none")),
        (
            "h",
            head(served=False, rejected=True),
            [
                edge(state="retired", judged_version=0, **GONE),
                edge(state="kept", judged_version=0, **GONE),
            ],
            Verdict("judge"),
        ),
    ],
)
def test_standing_rows_that_are_not_served(
    name: str, h: HeadView, edges: list[EdgeView], want: Verdict
) -> None:
    assert verdict(h, edges) == want, name


@pytest.mark.parametrize(
    ("name", "h", "edges", "want"),
    [
        (
            "a",
            head(served=False, rejected=True),
            [edge(state="refused", **GONE_PRIVATE)],
            Verdict("delete", "retention"),
        ),
        (
            "b",
            head(served=False, rejected=True),
            [edge(state="refused", cause="erasure")],
            Verdict("delete", "erasure"),
        ),
        ("c", head(served=False, rejected=True), [edge(state="refused", **GONE)], Verdict("none")),
        ("d", None, [edge(state="refused", **GONE, memory_id=EARLIER)], Verdict("none")),
        ("e", head(), [edge(state="refused", **GONE_PRIVATE)], Verdict("delete", "retention")),
        (
            "f",
            head(served=False, rejected=True),
            [edge(**GONE_PRIVATE)],
            Verdict("delete", "retention"),
        ),
        ("g", head(served=False, rejected=True), [edge(state="refused")], Verdict("none")),
    ],
)
def test_refused_edges(name: str, h: HeadView | None, edges: list[EdgeView], want: Verdict) -> None:
    got = verdict(h, edges, frozen="pinned" if name == "e" else "")
    assert got == want, name
    assert got.action != "release", name


def test_a_head_none_with_live_and_kept_edges_is_dropped() -> None:
    # `drop` names the key; the store drops only its live edges.
    assert verdict(None, [edge(**GONE), edge(state="kept", kept_by="pinned", **GONE)]) == Verdict(
        "drop"
    )


@pytest.mark.parametrize(
    ("name", "h", "own", "earlier", "frozen", "want"),
    [
        (
            "a",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("none"),
        ),
        (
            "b",
            head(),
            [edge(**GONE)],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "c",
            head(),
            [edge(**GONE_PRIVATE)],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "d",
            head(),
            [edge(**GONE)],
            [edge(state="kept", kept_by="restored", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "e",
            head(),
            [edge(**GONE)],
            [edge(state="refused", memory_id=EARLIER, **GONE)],
            "",
            Verdict("retire", "deleted"),
        ),
        (
            "f",
            head(),
            [],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("none"),
        ),
        (
            "g",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE_PRIVATE)],
            "",
            Verdict("delete", "retention"),
        ),
        (
            "h",
            head(),
            [edge()],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE_PRIVATE)],
            "pinned",
            Verdict("keep", "retention", "pinned"),
        ),
        (
            "i",
            head(),
            [edge()],
            [edge(state="retired", cause="erasure", memory_id=EARLIER, **GONE)],
            "",
            Verdict("delete", "erasure"),
        ),
        (
            "j",
            head(served=False, tombstoned=True, trace=CASCADE),
            [edge(state="retired", cause="deleted", changed_at=NOW - timedelta(days=2))],
            [edge(state="retired", cause="deleted", memory_id=EARLIER, **GONE)],
            "",
            Verdict("revive", "deleted"),
        ),
    ],
)
def test_own_and_earlier_incarnations(
    name: str,
    h: HeadView,
    own: list[EdgeView],
    earlier: list[EdgeView],
    frozen: str,
    want: Verdict,
) -> None:
    assert verdict(h, [*own, *earlier], frozen) == want, name


def test_the_privacy_cause_reads_own_edges_first() -> None:
    own = [edge(**GONE), edge(**GONE_PRIVATE)]
    earlier = [edge(cause="erasure", memory_id=EARLIER)]
    assert lineage.privacy_cause(own, earlier) == "retention"
    assert lineage.privacy_cause([edge(**GONE)], earlier) == "erasure"
    assert lineage.privacy_cause([edge(**GONE)], []) == ""
    # A provider's terms come first, wherever they stand: they keep no row.
    assert lineage.privacy_cause([*own, edge(cause=TERMS)], earlier) == TERMS
    assert lineage.privacy_cause(own, [edge(cause=TERMS, memory_id=EARLIER)]) == TERMS


def test_a_verdict_names_the_first_gone_document_when_no_privacy() -> None:
    edges = [edge(**GONE), replace(edge(**GONE), doc_cause="moved")]
    assert verdict(head(), edges) == Verdict("retire", "deleted")


ORPHANED = {"state": "retired", "cause": lineage.ORPHANED_CAUSE}


@pytest.mark.parametrize(
    ("name", "h", "frozen"),
    [
        ("served frozen", head(), "a person confirmed it"),
        ("rejected", head(served=False, rejected=True), ""),
        ("tombstoned", head(served=False, tombstoned=True), ""),
        ("no head", None, ""),
    ],
)
@pytest.mark.parametrize("earlier", [False, True])
def test_an_orphaned_mark_deletes_the_whole_key_ahead_of_r0(
    name: str, h: HeadView | None, frozen: str, earlier: bool
) -> None:
    """Fails when an edge carrying the orphaned purge's mark, the key's own or an earlier
    incarnation's, does not decide `delete` with cause `orphaned` whatever the head: a
    frozen head kept, a rejection's own rule taken first, or a gone head dropped."""
    marked = edge(**ORPHANED, memory_id=EARLIER if earlier else M)
    edges = [edge(), marked] if h is not None else [marked]
    assert verdict(h, edges, frozen) == Verdict("delete", lineage.ORPHANED_CAUSE), name


def test_a_deleted_orphaned_edge_marks_nothing() -> None:
    """Fails when an edge the purge already wrote `deleted` still decides the key: a purged
    key whose edges read deleted is left to the other rules."""
    gone = edge(state="deleted", cause=lineage.ORPHANED_CAUSE)
    assert not lineage.orphan_marked([gone])
    assert lineage.orphan_marked([gone, edge(**ORPHANED)])


@pytest.mark.parametrize(
    ("name", "h", "edges", "want"),
    [
        (
            "a provider's terms took a document",
            head(),
            [edge(**ORPHANED), edge(doc_live=False, doc_cause="rolling_expired")],
            "rolling_expired",
        ),
        (
            "an erasure stamped an own kept edge",
            head(),
            [edge(**ORPHANED), edge(state="kept", kept_by="attested", cause="erasure")],
            "erasure",
        ),
        (
            "an erasure stamped an earlier edge",
            head(served=False, tombstoned=True),
            [edge(**ORPHANED), edge(state="kept", cause="erasure", memory_id=EARLIER)],
            "erasure",
        ),
        (
            "the mark took the kept edge of a removed document",
            None,
            [edge(**ORPHANED, doc_live=False, doc_cause="source_removed")],
            "source_removed",
        ),
        ("no privacy cause", head(), [edge(**ORPHANED), edge(**GONE)], lineage.ORPHANED_CAUSE),
    ],
)
def test_an_orphaned_key_is_deleted_under_the_privacy_cause_behind_it(
    name: str, h: HeadView | None, edges: list[EdgeView], want: str
) -> None:
    """Fails when the orphaned purge's mark hides a privacy cause the key carries: deleted
    under `orphaned`, a provider's terms would leave the rows derived from it and an
    erasure would leave its edges' rows; or when a key no privacy removal reached is not
    deleted under `orphaned`."""
    assert verdict(h, edges, "a person confirmed it") == Verdict("delete", want), name
