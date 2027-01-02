"""knowledge.inspect's document check and anchor totals take only the documents the
caller's label scope serves. A broken anchor, an anchor warning or a Markdown link is
reported only from a live document the condition admits at its address, under the
namespace's name or a shadow set it reads: never from a document carrying a removal the
caller does not hold, one of a shadow set it does not read, or the tombstone a labelled
write left under the namespace when it moved the document into the shadow, whose anchors
stay at that address. A link into another namespace is broken unless a live document
the caller's scope there admits stands at its target, under the target's name or its
shadow. A place is named from the record that holds it. So a namespace holding hidden
documents, and a link target hidden from the caller, answer as when they hold nothing,
with the same statements. The statements run on clickhouse-local against the real
tables, under a loader that answers as the real one does: a scope of a target reads its
shadow's readable set and leaves out the target's rows that carry a removal the caller
does not hold."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.code.app.repo_scope import Repository
from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, link_targets, marks_read
from server.knowledge.app import document_checks as dc
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.check_rules import DEFAULT_BUDGETS
from server.knowledge.domain.check_rules import LINKS_SINCE_PARSE_VERSION as LINKS
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import (
    document_anchors,
    document_links,
    document_parses,
    documents,
    pg_documents,
)
from server.knowledge.store.document_parses import ParseCoverage
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl
from tests.unit.withheld_copies import SOURCE_ID, withhold

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, TEAM = "acme", "docs", "team"
SECRET = "secret"  # a namespace the caller cannot read
SHADOW, TEAM_SHADOW = naming.shadow_of(NS), naming.shadow_of(TEAM)
READ, HIDDEN = 7, 9  # a shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of a target the caller does not hold
# A configured repository that only the record a moved document left names.
MOVED_REPO = Repository("0123456789", "acme/moved", "moved-code")
CODES = ("anchor_broken", "anchor_invalid", "document_link_broken")
WARNING = [{"code": "bad_syntax", "declared": "x", "channel": "", "section": "", "detail": ""}]
# (section_key, line, raw, target_namespace, target_uri, alt_uri): a link to no document of
# the namespace, and one into TEAM.
LINKS_OF = [
    ("s", 3, "gone.md", "", "gone.md", ""),
    ("s", 4, "knowledge:team/x.md", TEAM, "x.md", ""),
]


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope, as the real loader builds it: each target's readable shadow
    set, and its removal the caller does not hold; a shadow named as a target is read
    plain. The org may hold labelled rows. The caller reads NS and TEAM, not SECRET: the
    reach check (`link_targets.in_reach`) and the withheld-copy filter are the real ones,
    over a stubbed grant."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        own = [t for t in names if not naming.is_shadow(t)]
        return LabelScope(
            targets=names,
            shadows={naming.shadow_of(t): (READ,) for t in own},
            unheld={t: (REMOVAL,) for t in own},
            loaded={naming.shadow_of(t): frozenset({READ, HIDDEN}) for t in own},
        )

    async def reach(org: str, namespace: str, role: Any) -> bool:
        return namespace in (NS, TEAM)

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(link_targets, "row_reach", reach)
    monkeypatch.setattr(dc, "repositories_by_id", lambda org: {MOVED_REPO.repo_id: MOVED_REPO})


def _doc(
    namespace: str,
    uri: str,
    label: int = 0,
    removed: Sequence[str] = (),
    tags: Sequence[str] = (),
    deleted: bool = False,
) -> str:
    gone = "toDateTime('2026-03-02 12:00:00', 'UTC')" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, tags, superseded_at, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label},"
        f" {list(removed)}, {list(tags)}, {gone}, toDateTime('2026-03-01 12:00:00', 'UTC'))"
    )


def _moved(namespace: str, uri: str) -> str:
    """The tombstone a labelled write leaves under the target when it stores the document
    in the shadow: it carries no label."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, superseded_at, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', '', 2, 'h-{uri}',"
        " toDateTime('2026-03-02 12:00:00', 'UTC'), toDateTime('2026-03-01 12:00:00', 'UTC'))"
    )


def _record(
    namespace: str,
    uri: str,
    heading: str = "Setup",
    links: Sequence[tuple[Any, ...]] = (),
    warned_in: str = "",
    repo: str = "",
) -> str:
    """A parse record current for the document at the address, with an anchor warning (in
    the section `warned_in`), one section under `heading`, two links (`links`, when
    given) and scoped to the repository `repo`, when given."""
    sections = [("s", ["Guide", heading], 1, 2, 0, 90, "h", "", "", "")]
    warnings = [{**WARNING[0], "section": warned_in}]
    return (
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, parse_version, md_links, anchor_warnings, sections, repo_ids,"
        f" version) VALUES ('{ORG}', '{namespace}', '{uri}', 1, 'h-{uri}', {LINKS},"
        f" {list(links or LINKS_OF)}, '{json.dumps(warnings)}', {sections},"
        f" {[repo] if repo else []}, 1)"
    )


def _anchor(namespace: str, uri: str) -> str:
    """A broken anchor of the document at the address that found no repository."""
    return (
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, section_key, section_path, channel, kind,"
        " declared, state, tracks, version) VALUES"
        f" ('{ORG}', '', '', 'gone', '{namespace}', '{uri}', 'k1', 's', ['Guide', 'Setup'],"
        " 'inline', 'symbol', 'gone', 'missing', 1, 1)"
    )


def _checked(namespace: str, uri: str, repo: str = "") -> list[str]:
    """What the check reports of a document at the address: its parse record (`_record`,
    scoped to `repo` when given) and a broken anchor that found no repository."""
    return [_record(namespace, uri, repo=repo), _anchor(namespace, uri)]


SERVED = [
    _doc(NS, "a.md"),
    *_checked(NS, "a.md"),
    _doc(SHADOW, "b.md", READ),
    *_checked(SHADOW, "b.md"),
    # a record left under the namespace's name at the shadow document's address
    _record(NS, "b.md", heading="Elsewhere"),
]
HIDDEN_DOCS = [
    _doc(SHADOW, "c.md", HIDDEN),
    *_checked(SHADOW, "c.md"),
    _doc(NS, "d.md", removed=[REMOVAL]),
    *_checked(NS, "d.md"),
    # moved into a set the caller does not read: its anchors and record, which names a
    # repository no served document's does, stay at the address under the target
    _moved(NS, "m.md"),
    *_checked(NS, "m.md", repo=MOVED_REPO.repo_id),
    _doc(SHADOW, "m.md", HIDDEN),
    *_checked(SHADOW, "m.md"),
]
# The link into TEAM: a document there that the caller's scope hides, or none.
TARGETS = {
    "no target": [],
    "a target carrying a removal": [_doc(TEAM, "x.md", removed=[REMOVAL])],
    "a target in a shadow set not read": [_doc(TEAM_SHADOW, "x.md", HIDDEN)],
    "a target moved into a shadow set not read": [
        _moved(TEAM, "x.md"),
        _doc(TEAM_SHADOW, "x.md", HIDDEN),
    ],
}
WORLDS = {
    "served documents alone": SERVED,
    "with hidden documents": [*SERVED, *HIDDEN_DOCS],
    **{f"with {name}": [*SERVED, *rows] for name, rows in TARGETS.items() if rows},
    "with every hidden row": [
        *SERVED,
        *HIDDEN_DOCS,
        *(r for rows in TARGETS.values() for r in rows),
    ],
}


def _world(rows: Sequence[str]) -> list[str]:
    tables = ("documents", "document_parses", "document_anchors", "document_links")
    return [*(ddl(t) for t in tables), *rows]


def _on(monkeypatch: pytest.MonkeyPatch, ch: LocalCH) -> None:
    for module in (document_anchors, document_parses, documents, document_links):
        monkeypatch.setattr(module, "_default_client", lambda: ch)


async def _named(uris: Sequence[str]) -> list[str]:
    return list(uris)


async def _report(codes: Sequence[str] = CODES) -> tuple[Any, ...]:
    """The check's answer on `codes` and the anchor totals, inside a request, with whether
    the request held its store figures back."""
    with request_work.bind(request_work.RequestWork()):
        out = await dc.run_checks(
            ORG,
            NS,
            codes=codes,
            sample_limit=20,
            named=_named,
            mark_namespaces=marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP),
        )
        totals = await document_anchors.totals(ORG, NS, [""])
        withheld = request_work.store_parts_withheld()
    findings = [f.model_dump() for f in out.findings]
    rolled = [
        (r["state"], r["channel"], int(r["anchors"]), int(r["documents"]), int(r["rolled"]))
        for r in totals
    ]
    return findings, out.rules_run, out.rules_skipped, out.skipped, sorted(rolled), withheld


async def _answer(
    monkeypatch: pytest.MonkeyPatch, rows: Sequence[str], codes: Sequence[str] = CODES
) -> tuple[Any, ...]:
    ch = RecordedCH(*_world(rows))
    _on(monkeypatch, ch)
    report = await _report(codes)
    sent = sorted(repr((sql, sorted(params.items()))) for sql, params, _ in ch.answers)
    return report, sent


def _places(report: tuple[Any, ...]) -> dict[str, list[tuple[str, str, str]]]:
    return {
        f["code"]: [(s["source_uri"], s["section"], s["detail"]) for s in f["sections"]]
        for f in report[0]
    }


@pytest.mark.parametrize("rows", WORLDS.values(), ids=WORLDS.keys())
async def test_the_check_and_the_anchor_totals_answer_as_when_hidden_rows_are_absent(
    monkeypatch: pytest.MonkeyPatch, rows: list[str]
) -> None:
    """Fails when a finding, a count, a `skipped` line, the anchor totals or a statement
    the check sends depends on a row the caller's scope hides: a document carrying a
    removal the caller does not hold, one of a shadow set it does not read, the anchors
    left at an address whose document a labelled write moved into such a set, or a link
    target in another namespace hidden the same ways. Both worlds hold the request's store
    figures back."""
    alone = await _answer(monkeypatch, WORLDS["served documents alone"])
    assert await _answer(monkeypatch, rows) == alone


# Rows a plain scope, which reads no shadow, is served none of: a document in the shadow,
# one moved into it, and a link target in TEAM's shadow, moved there or not.
PLAIN_HIDDEN = {
    "a document in the shadow": [_doc(SHADOW, "c.md", READ), *_checked(SHADOW, "c.md")],
    "a document moved into the shadow": [
        _moved(NS, "m.md"),
        *_checked(NS, "m.md", repo=MOVED_REPO.repo_id),
        _doc(SHADOW, "m.md", READ),
        *_checked(SHADOW, "m.md"),
    ],
    "a target in the shadow": [_doc(TEAM_SHADOW, "x.md", READ)],
    "a target moved into the shadow": [_moved(TEAM, "x.md"), _doc(TEAM_SHADOW, "x.md", READ)],
}


@pytest.mark.parametrize("rows", PLAIN_HIDDEN.values(), ids=PLAIN_HIDDEN.keys())
async def test_a_plain_scope_answers_as_when_the_shadows_hold_nothing(
    monkeypatch: pytest.MonkeyPatch, rows: list[str]
) -> None:
    """A caller whose scope keeps every row of the names it reads and reads no shadow: fails
    when a finding, a count, the anchor totals or a statement depends on a shadow's row."""

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", plain)
    own = [_doc(NS, "a.md"), *_checked(NS, "a.md")]
    alone = await _answer(monkeypatch, own)
    assert [(uri, section) for uri, section, _ in _places(alone[0])["anchor_broken"]] == [
        ("a.md", "Setup")
    ]
    assert await _answer(monkeypatch, [*own, *rows]) == alone


async def test_the_check_reports_each_served_document_named_from_its_own_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A served document in the shadow is checked as one under the namespace's name, its
    places named from the shadow's record. Fails when its anchors are not read, or when a
    place of it is named from a record under the namespace's name."""
    (report, _) = await _answer(monkeypatch, SERVED)
    guide = "Setup"  # as the record names the section
    assert _places(report) == {
        "anchor_broken": [
            (uri, guide, "`gone` (inline symbol): missing — nothing at the indexed head")
            for uri in ("a.md", "b.md")
        ],
        "anchor_invalid": [(uri, "", "`x` is not an anchor: ") for uri in ("a.md", "b.md")],
        "document_link_broken": [
            (uri, guide, f"link to `{raw}`: no Loom document there")
            for uri in ("a.md", "b.md")
            for raw in ("gone.md", "knowledge:team/x.md")
        ],
    }
    assert [f["count"] for f in report[0]] == [2, 2, 2]
    assert report[4] == [("", "", 2, 2, 3), ("missing", "inline", 2, 2, 0)]
    assert report[5]


@pytest.mark.parametrize(
    "target",
    [[_doc(TEAM, "x.md")], [_moved(TEAM, "x.md"), _doc(TEAM_SHADOW, "x.md", READ)]],
    ids=["under the target", "moved into a shadow set the caller reads"],
)
async def test_a_link_to_a_served_document_in_another_namespace_holds(
    monkeypatch: pytest.MonkeyPatch, target: list[str]
) -> None:
    """A link into another namespace holds at a live document the caller's scope there
    admits, a document a labelled write moved into a shadow set the caller reads included:
    fails when such a link is reported broken."""
    (report, _) = await _answer(monkeypatch, [*SERVED, *target])
    links = _places(report)["document_link_broken"]
    assert [raw for _, _, raw in links] == ["link to `gone.md`: no Loom document there"] * 2


# A live document under the namespace and a copy of it the caller keeps in the shadow, at
# one address, each with its own record and a broken anchor under one key.
KEPT_PAIR = [
    _doc(NS, "k.md"),
    _record(NS, "k.md", heading="Own", warned_in="Own"),
    _anchor(NS, "k.md"),
    _doc(SHADOW, "k.md", READ),
    _record(SHADOW, "k.md", heading="Kept", warned_in="Kept"),
    _anchor(SHADOW, "k.md"),
]


async def test_a_kept_pairs_records_name_their_own_places(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every place of either document of a kept pair, an anchor warning's included, is
    named from its own record, and its anchor is a place of its own. Fails when two places
    of the pair that share a position take one record's section, or merge."""
    (report, _) = await _answer(monkeypatch, KEPT_PAIR)
    places = _places(report)
    assert places["anchor_invalid"] == [
        ("k.md", section, "`x` is not an anchor: ") for section in ("Own", "Kept")
    ]
    assert [section for _, section, _ in places["anchor_broken"]] == ["Own", "Kept"]
    # by the name that stores the record, then by ordinal
    assert [section for _, section, _ in places["document_link_broken"]] == [
        "Own",
        "Own",
        "Kept",
        "Kept",
    ]


@pytest.mark.parametrize("code", CODES)
async def test_a_kept_pairs_places_page_one_at_a_time_to_the_end(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """Paged one place at a time from each cursor, a kept pair's places are each listed
    once, the shadow's after the namespace's: fails when a page ending between two places
    at one position drops the second, as a key or a read's bound without the name that
    stores the record does."""
    _on(monkeypatch, LocalCH(*_world(KEPT_PAIR)))
    listed: list[str] = []
    after = None
    for _ in range(6):
        with request_work.bind(request_work.RequestWork()):
            out = await dc.run_checks(
                ORG,
                NS,
                codes=[code],
                sample_limit=1,
                after=after,
                named=_named,
                mark_namespaces=marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP),
            )
        (found,) = out.findings
        listed += [s.section for s in found.sections]
        if found.next_sample_cursor is None:
            break
        scope = dc.cursor_scope(ORG, NS, code, source_uri="", budgets=DEFAULT_BUDGETS)
        after = dc.after_key(code, found.next_sample_cursor, scope)
    each = 2 if code == "document_link_broken" else 1
    assert listed == ["Own"] * each + ["Kept"] * each


# A source of NS's `a.md` in TEAM, which a built-from edge names.
SOURCE = "s.md"


def _derived(state: str, namespace: str = TEAM) -> str:
    """`a.md`'s built-from edge to SOURCE in `namespace`, with the state an edge stores of
    its source."""
    return (
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        " declared_by, target_namespace, target_uri, state, target_key, version) VALUES"
        f" ('{ORG}', '{NS}', 'a.md', 'derived_from', '00000000-0000-4000-8000-000000000001',"
        f" 'field', '{namespace}', '{SOURCE}', '{state}', 5, 1)"
    )


# A source hidden from the caller, with the edge's stored state, and the namespace it is
# in: it reads as a source absent from that namespace.
HIDDEN_SOURCES = {
    "live, carrying a removal": (
        TEAM,
        [_derived("live"), _doc(TEAM, SOURCE, removed=[REMOVAL])],
    ),
    "deleted, carrying a removal": (
        TEAM,
        [_derived("deleted"), _doc(TEAM, SOURCE, removed=[REMOVAL], deleted=True)],
    ),
    "live in a shadow set not read": (
        TEAM,
        [_derived("live"), _doc(TEAM_SHADOW, SOURCE, HIDDEN)],
    ),
    "deleted in a shadow set not read": (
        TEAM,
        [_derived("deleted"), _doc(TEAM_SHADOW, SOURCE, HIDDEN, deleted=True)],
    ),
    "moved into a shadow set not read": (
        TEAM,
        [_derived("live"), _moved(TEAM, SOURCE), _doc(TEAM_SHADOW, SOURCE, HIDDEN)],
    ),
    "live, in a namespace the caller cannot read": (
        SECRET,
        [_derived("live", SECRET), _doc(SECRET, SOURCE)],
    ),
    "deleted, in a namespace the caller cannot read": (
        SECRET,
        [_derived("deleted", SECRET), _doc(SECRET, SOURCE, deleted=True)],
    ),
}
GONE = ("derived_from_gone",)


@pytest.mark.parametrize(("namespace", "rows"), HIDDEN_SOURCES.values(), ids=HIDDEN_SOURCES.keys())
async def test_a_source_hidden_from_the_caller_reads_alike_whatever_its_state(
    monkeypatch: pytest.MonkeyPatch, namespace: str, rows: list[str]
) -> None:
    """A built-from source the caller's labels hide, or in a namespace it cannot read, live
    or deleted, is no longer available to it, as an absent one is, with the same
    statements: the check judges each edge's source for its caller, never by the state the
    edge stores. Fails when a hidden source's state adds, drops or changes a place, or
    changes what is sent."""
    linked = [_doc(NS, "a.md")]
    absent = await _answer(monkeypatch, [*linked, _derived("gone", namespace)], GONE)
    assert await _answer(monkeypatch, [*linked, *rows], GONE) == absent
    assert _places(absent[0])["derived_from_gone"] == [
        ("a.md", "", "a source it was built from is no longer available")
    ]


def _postgres(
    monkeypatch: pytest.MonkeyPatch, heads: dict[str, dict[str, pg_documents.Head]]
) -> list[tuple[str, list[str]]]:
    """The Postgres authority, whose committed heads are `heads` by namespace, each head
    row holding the columns a read asks for (`label_scope.DEPENDENT_COLUMNS` and those of
    a version read), and whose heads no confirming read changes: the names and addresses
    each head read asks for."""
    asked: list[tuple[str, list[str]]] = []

    async def read(
        org: str, namespace: str, uris: Sequence[str], *, columns: Sequence[str] = (), **_: Any
    ) -> dict[str, pg_documents.Head]:
        asked.append((namespace, list(uris)))
        held = heads.get(namespace, {})
        return {u: held[u] for u in uris if u in held}

    async def confirmed(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", read)
    monkeypatch.setattr(documents, "_confirm", confirmed)
    return asked


def _head(version: int, *, label: int = 0, deleted: bool = False, owed: bool) -> pg_documents.Head:
    """SOURCE's committed head at `version`, carrying `label`, deleted when `deleted`,
    with its delivery to ClickHouse owed when `owed`."""
    gone = datetime(2026, 3, 2, 12, tzinfo=UTC) if deleted else None
    row = {
        "source_uri": SOURCE,
        "version": version,
        "superseded_at": gone,
        "label_set_id": label,
        "reach_removed": (),
        "input_namespaces": [],
    }
    return pg_documents.Head(row, owed=owed)


async def test_a_source_the_postgres_authority_holds_and_clickhouse_does_not_reads_as_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, a source committed and not yet published to ClickHouse
    is no longer available, as a link to it is missing: both halves of the judgement
    answer from ClickHouse's rows, and the only head read is the moved-address term's, of
    the shadow's owed heads at the source's address (`moved_and`). Fails when the deleted
    half reads the target's committed heads, which hold the source, and reads it as
    deleted."""
    asked = _postgres(monkeypatch, {TEAM: {SOURCE: _head(1, owed=True)}})
    linked = [_doc(NS, "a.md"), _derived("live")]
    (report, _) = await _answer(monkeypatch, linked, GONE)
    assert _places(report)["derived_from_gone"] == [
        ("a.md", "", "a source it was built from is no longer available")
    ]
    assert asked == [(TEAM_SHADOW, [SOURCE])]


async def test_a_moved_source_whose_shadow_row_is_owed_is_not_read_as_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, a source a labelled write moved into a shadow set the
    caller does not read, whose tombstone under the target is published and whose row in
    the shadow still waits on its publication, is no longer available, as an absent
    source is: the moved-address term reads the shadow's owed heads and leaves the
    tombstone out. Fails when the tombstone, which nothing in ClickHouse outranks yet,
    reads as a deleted source."""
    heads = {
        TEAM: {SOURCE: _head(2, deleted=True, owed=False)},
        TEAM_SHADOW: {SOURCE: _head(3, label=HIDDEN, owed=True)},
    }
    asked = _postgres(monkeypatch, heads)
    linked = [_doc(NS, "a.md"), _derived("live"), _moved(TEAM, SOURCE)]
    (report, _) = await _answer(monkeypatch, linked, GONE)
    assert _places(report)["derived_from_gone"] == [
        ("a.md", "", "a source it was built from is no longer available")
    ]
    assert (TEAM_SHADOW, [SOURCE]) in asked


@pytest.mark.parametrize(
    ("rows", "detail"),
    [
        ([_derived("live"), _doc(TEAM, SOURCE)], None),
        ([_derived("deleted"), _doc(TEAM, SOURCE, deleted=True)], "was deleted"),
        ([_derived("live"), _doc(TEAM_SHADOW, SOURCE, READ)], None),
    ],
    ids=["live", "deleted", "live in a shadow set the caller reads"],
)
async def test_a_source_the_caller_is_served_is_judged_by_what_it_is_served(
    monkeypatch: pytest.MonkeyPatch, rows: list[str], detail: str | None
) -> None:
    """A source the caller is served live holds; one it is served deleted was deleted."""
    (report, _) = await _answer(monkeypatch, [_doc(NS, "a.md"), *rows], GONE)
    gone = _places(report)["derived_from_gone"]
    assert gone == (
        [] if detail is None else [("a.md", "", f"a source it was built from {detail}")]
    )


# A native source's tag, on a document it wrote.
TAG = source_tag("wiki")
# What each record's two links name, as a place shows them.
LINKED = ("gone.md", "knowledge:team/x.md")


async def test_a_link_to_a_withheld_native_document_in_the_shadow_reads_as_one_to_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document labelled from its first write, stored only in TEAM's shadow under a set
    the caller reads, whose native source is withheld: a read of it withholds it, judging
    the tags of what the caller's scope serves there. A link to it is broken as a link to
    an address that holds nothing is, with the same statements. Fails when the withhold is
    judged by the rows under TEAM's own name alone, which hold none."""

    async def native(org: str, namespaces: Sequence[str], ch: Any) -> copy_freshness.Withheld:
        tagged = frozenset((ns, TAG) for ns in namespaces if ns == TEAM)
        return copy_freshness.Withheld(org=org, tagged=tagged)

    monkeypatch.setattr(copy_freshness, "_native", native)
    nothing = await _answer(monkeypatch, SERVED)
    held = await _answer(monkeypatch, [*SERVED, _doc(TEAM_SHADOW, "x.md", READ, tags=[TAG])])
    assert held == nothing
    links = [raw for _, _, raw in _places(held[0])["document_link_broken"]]
    assert links == [f"link to `{raw}`: no Loom document there" for raw in LINKED] * 2


# A copy of an assigned source of TEAM, at an address a link names.
COPY = assigned_uri(SOURCE_ID, "doc-1")


async def test_a_link_to_a_withheld_copy_reads_as_one_to_an_address_that_holds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link into another namespace at a copy the withhold bound leaves out of every read
    is broken as a link to an address that holds nothing is, and the check sends the same
    statements: the documents are judged at every target in a namespace the caller reads,
    and the withheld copies among those targets are left out of that answer. Fails when a
    withheld copy drops its target before the judgement, which then sends other keys."""
    link = ("s", 5, f"knowledge:team/{COPY}", TEAM, COPY, "")
    linked = [_doc(NS, "a.md"), _record(NS, "a.md", links=[link])]
    nothing = await _answer(monkeypatch, linked)
    assert withhold(ORG, TEAM) == COPY  # its source was last verified past the bound
    held = await _answer(monkeypatch, [*linked, _doc(TEAM, COPY)])
    assert held == nothing
    assert _places(held[0])["document_link_broken"] == [
        ("a.md", "Setup", f"link to `knowledge:team/{COPY}`: no Loom document there")
    ]


async def _covered(*_: Any, **__: Any) -> ParseCoverage:
    return ParseCoverage(live=1, unparsed=0, before_links=0, links_cut=0, before_bytes=0)


@pytest.mark.parametrize(
    "error",
    [RuntimeError("label state unread"), LabelStateUnavailable()],
    ids=["a scope read that fails", "a label state the loader refuses"],
)
async def test_the_check_and_the_anchor_totals_refuse_when_the_label_scope_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Each read that takes the caller's scope fails when the scope cannot be loaded: the
    anchor totals, the broken anchors and the judgement of link targets in another
    namespace answer nothing under no condition. In the check, whose coverage read (which
    loads the scope first) is stubbed here, a failed scope read skips each rule by name,
    with no finding and a `skipped` line naming the error alone; a label state the loader
    refuses (`LabelStateUnavailable`, a 503) fails the check. Fails when any of them
    answers without the caller's condition."""

    async def unread(org: str, targets: Any) -> LabelScope:
        raise error

    monkeypatch.setattr(label_scope, "_loader", unread)
    _on(monkeypatch, LocalCH(*_world([*SERVED, *HIDDEN_DOCS])))
    with pytest.raises(type(error)):
        await document_anchors.totals(ORG, NS, [""])
    with pytest.raises(type(error)):
        await document_anchors.broken(ORG, NS, code_namespaces=[""], after=None, limit=10)
    with pytest.raises(type(error)):
        await documents.served_live_at(ORG, {(TEAM, "x.md")})
    monkeypatch.setattr(document_parses, "parse_coverage", _covered)
    checked = dc.run_checks(
        ORG,
        NS,
        codes=CODES,
        sample_limit=20,
        named=_named,
        mark_namespaces=marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP),
    )
    if isinstance(error, LabelStateUnavailable):
        with pytest.raises(LabelStateUnavailable):
            await checked
        return
    out = await checked
    assert (out.findings, out.rules_run) == ([], [])
    assert out.rules_skipped == dict.fromkeys(CODES, "RuntimeError")
    # the rules run at once, so their lines come in the order they fail
    assert sorted(out.skipped) == [f"{code}: RuntimeError" for code in sorted(CODES)]
