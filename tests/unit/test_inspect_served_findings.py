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
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import document_checks as dc
from server.knowledge.app import link_targets, marks_read
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.check_rules import LINKS_SINCE_PARSE_VERSION as LINKS
from server.knowledge.store import document_anchors, document_parses, documents
from server.knowledge.store.document_parses import ParseCoverage
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl
from tests.unit.withheld_copies import SOURCE_ID, withhold

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, TEAM = "acme", "docs", "team"
SHADOW, TEAM_SHADOW = naming.shadow_of(NS), naming.shadow_of(TEAM)
READ, HIDDEN = 7, 9  # a shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of a target the caller does not hold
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
    plain. The caller reads NS and TEAM: the reach check (`link_targets.in_reach`) and the
    withheld-copy filter are the real ones, over a stubbed grant."""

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

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(link_targets, "row_reach", reach)
    monkeypatch.setattr(dc, "repositories_by_id", lambda org: {})


def _doc(namespace: str, uri: str, label: int = 0, removed: Sequence[str] = ()) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label},"
        f" {list(removed)}, toDateTime('2026-03-01 12:00:00', 'UTC'))"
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
    namespace: str, uri: str, heading: str = "Setup", links: Sequence[tuple[Any, ...]] = ()
) -> str:
    """A parse record current for the document at the address, with an anchor warning,
    one section under `heading` and two links (`links`, when given)."""
    sections = [("s", ["Guide", heading], 1, 2, 0, 90, "h", "", "", "")]
    return (
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, parse_version, md_links, anchor_warnings, sections, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 1, 'h-{uri}', {LINKS}, {list(links or LINKS_OF)},"
        f" '{json.dumps(WARNING)}', {sections}, 1)"
    )


def _checked(namespace: str, uri: str) -> list[str]:
    """What the check reports of a document at the address: its parse record (`_record`)
    and a broken anchor that found no repository."""
    return [
        _record(namespace, uri),
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, section_key, section_path, channel, kind,"
        " declared, state, tracks, version) VALUES"
        f" ('{ORG}', '', '', 'gone', '{namespace}', '{uri}', 'k1', 's', ['Guide', 'Setup'],"
        " 'inline', 'symbol', 'gone', 'missing', 1, 1)",
    ]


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
    # moved into a set the caller does not read: its anchors and record stay at the
    # address under the target
    _moved(NS, "m.md"),
    *_checked(NS, "m.md"),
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
    tables = ("documents", "document_parses", "document_anchors")
    return [*(ddl(t) for t in tables), *rows]


def _on(monkeypatch: pytest.MonkeyPatch, ch: LocalCH) -> None:
    for module in (document_anchors, document_parses, documents):
        monkeypatch.setattr(module, "_default_client", lambda: ch)


async def _named(uris: Sequence[str]) -> list[str]:
    return list(uris)


async def _report() -> tuple[Any, ...]:
    """The check's answer on CODES and the anchor totals, inside a request, with whether
    the request held its store figures back."""
    with request_work.bind(request_work.RequestWork()):
        out = await dc.run_checks(
            ORG,
            NS,
            codes=CODES,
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


async def _answer(monkeypatch: pytest.MonkeyPatch, rows: Sequence[str]) -> tuple[Any, ...]:
    ch = RecordedCH(*_world(rows))
    _on(monkeypatch, ch)
    report = await _report()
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
