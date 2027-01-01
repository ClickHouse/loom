"""knowledge.inspect's counts of a repository's open code marks, their 30-day trend, the
flag precision's closed parts and old open marks, and the namespace's open marks by state
count only the marks and mark events the caller's label scope serves, as a `repo` list
serves them: under the namespace's name and the shadow sets it reads, a shadow's only
where its episode is served, and only of documents the condition admits. A namespace a
trend candidate names is kept only for an event the scope serves. A hidden document's
marks and events answer as none, with the same statements. The statements run on
clickhouse-local against the real tables, under a loader that answers as the real one
does: a scope of a target reads its shadow's readable set and leaves out the target's rows
that carry a removal the caller does not hold."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.store import document_marks
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, REPO = "acme", "docs", "r1"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
MARK = "00000000-0000-4000-8000-0000000000{:02d}"
OPENED, CLOSED = date(2026, 3, 2), date(2026, 3, 3)  # the days of the trend
SINCE = datetime(2026, 3, 2)  # the flag precision's window starts after every open mark

# (namespace, source_uri, label set, removal entries): one served document under each
# name, and one the scope hides under each.
SERVED = [(NS, "a.md", 0, ()), (SHADOW, "b.md", READ, ())]
HIDDEN_DOCS = [
    (SHADOW, "c.md", HIDDEN, ()),
    (NS, "d.md", 0, (REMOVAL,)),
    (NS, "e.md", 0, (REMOVAL,)),
]


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope, as the real loader builds it: a target's readable shadow set,
    and its removal the caller does not hold; a shadow named as a target is read plain."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if NS not in names:
            return LabelScope(targets=names)
        return LabelScope(
            targets=names,
            shadows={SHADOW: (READ,)},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({READ, HIDDEN})},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


def _document(
    n: int, namespace: str, uri: str, label: int, removed: Any, withheld: int
) -> list[str]:
    """The document, an open code mark on it in REPO opened before the window, and a mark
    that opened on OPENED and closed on CLOSED, each with its episode, carrying the label
    of the document version it describes, and its events."""
    rows = [
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label},"
        f" {list(removed)}, toDateTime('2026-03-01 12:00:00', 'UTC'))",
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 's', 'code', '{MARK.format(n)}', ['Guide', 's'],"
        f" ['{REPO}'], 'changed', 0, 0, toDateTime64('2026-03-01 09:00:00', 3),"
        " toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3), 1)",
    ]
    for mark, is_open in ((n, 1), (n + 50, 0)):
        rows.append(
            "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
            " mark_id, open, worst_state, opened_at, changed_at, version, label_set_id,"
            f" withheld) VALUES ('{ORG}', '{namespace}', '{uri}', 's', 'code',"
            f" '{MARK.format(mark)}', {is_open}, 'changed',"
            " toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3),"
            f" 1, {label}, {withheld})"
        )
    for mark, day, event in ((n, OPENED, "opened"), (n + 50, OPENED, "opened")) + (
        (n + 50, CLOSED, "closed"),
        (n + 50, CLOSED, "part_closed"),
    ):
        rows.append(
            "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
            " mark_id, at, cause, event, opened_at, channel, state, how, closer) VALUES"
            f" ('{ORG}', '{REPO}', '{day}', '{namespace}', '{uri}', '{MARK.format(mark)}',"
            f" toDateTime64('{day} 10:00:00', 3), 'code', '{event}',"
            f" toDateTime64('{OPENED} 10:00:00', 3), 'inline', 'changed', 'text_changed',"
            " 'person')"
        )
    return rows


def _world(docs: Any, *, withheld: frozenset[str] = frozenset()) -> list[str]:
    tables = ("documents", "document_open_marks", "document_marks", "document_mark_events")
    rows = [
        statement
        for n, (namespace, uri, label, removed) in enumerate(docs, start=1)
        for statement in _document(n, namespace, uri, label, removed, int(uri in withheld))
    ]
    return [*(ddl(t) for t in tables), *rows]


WORLDS = {"served documents alone": SERVED, "with hidden ones": [*SERVED, *HIDDEN_DOCS]}


async def _counts(ch: Any) -> tuple[Any, ...]:
    """Every count inspect reads of NS and REPO, through `ch`."""
    open_now = await document_marks.repo_open_count(ORG, [NS], REPO, ch=ch)
    events = await document_marks.daily_events(ORG, [NS], REPO, first=OPENED, last=CLOSED, ch=ch)
    states = await document_marks.namespace_states(ORG, NS, ch=ch)
    parts, open_old = await document_marks.precision_counts(ORG, REPO, [NS], since=SINCE, ch=ch)
    closed = sorted((r["how"], r["closer"], int(r["closed"])) for r in parts)
    return open_now, events, states, closed, open_old


# The two served documents: their two open marks, the four marks opened on OPENED and the
# two closed on CLOSED, and the two parts those closes closed.
ANSWER = (
    2,
    {OPENED: (4, 0), CLOSED: (0, 2)},
    {"code.changed": 2},
    [("text_changed", "person", 2)],
    2,
)


@pytest.mark.parametrize("docs", WORLDS.values(), ids=WORLDS.keys())
async def test_inspects_counts_take_only_the_marks_and_events_the_scope_serves(docs: Any) -> None:
    """Fails when a count takes a mark or an event of a document the scope hides (one whose
    removal the caller does not hold, or one of a shadow set it does not read), or leaves
    out one of a served document stored in the shadow: the world with hidden documents
    answers as the world without them."""
    assert await _counts(LocalCH(*_world(docs))) == ANSWER


@pytest.mark.parametrize(
    ("withheld", "answer"),
    [
        (frozenset(), ANSWER),
        (
            frozenset({"b.md"}),
            (
                1,
                {OPENED: (2, 0), CLOSED: (0, 1)},
                {"code.changed": 1},
                [("text_changed", "person", 1)],
                1,
            ),
        ),
    ],
    ids=["served", "withheld"],
)
async def test_a_shadow_documents_marks_count_only_with_a_served_episode(
    withheld: frozenset[str], answer: tuple[Any, ...]
) -> None:
    """An open row and an event carry no label: a shadow address holds in turn documents
    of label sets a reader may not read, so each episode's label decides. Fails when a
    served shadow document's withheld episode counts its mark or event, or a served one
    does not."""
    assert await _counts(LocalCH(*_world(SERVED, withheld=withheld))) == answer


async def test_the_statements_are_the_same_with_and_without_a_hidden_document() -> None:
    """The label scope alone picks each statement and its parameters: fails when a hidden
    document changes what inspect's counts send."""
    sent = []
    for docs in WORLDS.values():
        ch = RecordedCH(*_world(docs))
        await _counts(ch)
        sent.append([(sql, params) for sql, params, _ in ch.answers])
    assert sent[0] == sent[1]


@pytest.mark.parametrize(
    ("docs", "kept"),
    [(SERVED, [NS]), ([SERVED[1]], [NS]), (HIDDEN_DOCS, [])],
    ids=["served documents", "a served document in the shadow", "hidden documents alone"],
)
async def test_a_trend_candidate_is_kept_only_for_an_event_the_scope_serves(
    docs: Any, kept: list[str]
) -> None:
    """A namespace the trend reads the events of counts toward the cap of 200 only when it
    holds an event in the days that the scope serves, under its name or its shadow's:
    fails when a namespace whose events are all of hidden documents is kept, or one whose
    only served event is stored in its shadow is dropped."""
    found = await document_marks.served_event_namespaces(
        ORG, [NS], REPO, first=OPENED, last=CLOSED, ch=LocalCH(*_world(docs))
    )
    assert found == kept


async def test_a_trend_candidate_the_scope_leaves_nothing_out_of_is_kept_unread() -> None:
    """Only a candidate whose own rows the scope leaves out is judged: fails when the
    judgement binds `other`, whose rows the scope keeps, or drops it."""
    ch = RecordedCH(*_world(HIDDEN_DOCS))
    found = await document_marks.served_event_namespaces(
        ORG, ["other", NS], REPO, first=OPENED, last=CLOSED, ch=ch
    )
    assert found == ["other"]
    assert len(ch.answers) == 1
    assert not any("other" in repr(value) for value in ch.answers[0][1].values())


async def test_a_count_over_more_namespaces_than_one_statement_binds_adds_its_pieces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count over namespaces whose names and shadows one form field cannot carry runs
    once per piece (`label_scope.pieces`), each under its own scope: fails when the pieces'
    counts are not added up."""

    def one_at_a_time(targets: Any) -> Iterator[list[str]]:
        yield from ([t] for t in sorted(set(targets)))

    monkeypatch.setattr(label_scope, "pieces", one_at_a_time)
    other = [("team", "e.md", 0, ())]
    ch = RecordedCH(*_world([*SERVED, *HIDDEN_DOCS, *other]))
    open_now = await document_marks.repo_open_count(ORG, [NS, "team"], REPO, ch=ch)
    events = await document_marks.daily_events(
        ORG, [NS, "team"], REPO, first=OPENED, last=CLOSED, ch=ch
    )
    parts, open_old = await document_marks.precision_counts(
        ORG, REPO, [NS, "team"], since=SINCE, ch=ch
    )
    assert (open_now, events, open_old) == (3, {OPENED: (6, 0), CLOSED: (0, 3)}, 3)
    assert [int(r["closed"]) for r in parts] == [3]
    assert len(ch.answers) == 2 + 2 + 2 * 2
