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
from server.knowledge.app import marks_read
from server.knowledge.store import document_marks
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl, summarized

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
# A shadow document whose head carries a set the caller does not read while its marks'
# episodes carry one it reads, as a head replaced under another label keeps the episodes
# of the version before: the episode test passes its marks and events, and only the
# document decides.
REPLACED = (SHADOW, "r.md", HIDDEN, ())
REPLACED_EPISODES = {"r.md": READ}


def _loads(monkeypatch: pytest.MonkeyPatch, **removals: Any) -> None:
    """The request's scope, as the real loader builds it: a target's readable shadow set,
    and `removals`' fields for what it read of the target's removals; a scope that does
    not name NS is read plain."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if NS not in names:
            return LabelScope(targets=names)
        return LabelScope(
            targets=names,
            shadows={SHADOW: (READ,)},
            loaded={SHADOW: frozenset({READ, HIDDEN})},
            **removals,
        )

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A removal of the target the caller does not hold."""
    _loads(monkeypatch, unheld={NS: (REMOVAL,)})


def _document(
    n: int, namespace: str, uri: str, label: int, removed: Any, withheld: int, episode: int
) -> list[str]:
    """The document, an open code mark on it in REPO opened before the window, and a mark
    that opened on OPENED and closed on CLOSED, each with its episode, carrying `episode`,
    the label of the document version it describes, and its events."""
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
            f" 1, {episode}, {withheld})"
        )
    for mark, day, event in (
        (n, OPENED, "opened"),
        (n + 50, OPENED, "opened"),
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


def _world(
    docs: Any, *, withheld: frozenset[str] = frozenset(), episodes: dict[str, int] | None = None
) -> list[str]:
    """The tables and `docs`, the episodes of those named in `withheld` withheld, and each
    episode carrying its document's label unless `episodes` gives another by source_uri."""
    tables = ("documents", "document_open_marks", "document_marks", "document_mark_events")
    labels = episodes or {}
    rows = [
        statement
        for n, (namespace, uri, label, removed) in enumerate(docs, start=1)
        for statement in _document(
            n, namespace, uri, label, removed, int(uri in withheld), labels.get(uri, label)
        )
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
# One served document's marks and events.
ONE_SERVED = (
    1,
    {OPENED: (2, 0), CLOSED: (0, 1)},
    {"code.changed": 1},
    [("text_changed", "person", 1)],
    1,
)


@pytest.mark.parametrize("docs", WORLDS.values(), ids=WORLDS.keys())
async def test_inspects_counts_take_only_the_marks_and_events_the_scope_serves(docs: Any) -> None:
    """Fails when a count takes a mark or an event of a document the scope hides (one whose
    removal the caller does not hold, or one of a shadow set it does not read), or leaves
    out one of a served document stored in the shadow: the world with hidden documents
    answers as the world without them."""
    assert await _counts(LocalCH(*_world(docs))) == ANSWER


@pytest.mark.parametrize("docs", WORLDS.values(), ids=WORLDS.keys())
async def test_removals_that_could_not_be_read_hide_every_document_that_carries_one(
    monkeypatch: pytest.MonkeyPatch, docs: Any
) -> None:
    """Where the loader could not read the removals, every row that carries one is hidden.
    Fails when a count then takes a mark or an event of such a document, or a candidate
    whose marks and events are all of hidden documents is kept."""
    _loads(monkeypatch, summary_unread=True)
    assert await _counts(LocalCH(*_world(docs))) == ANSWER
    hidden = LocalCH(*_world(HIDDEN_DOCS))
    names = [NS, SHADOW]
    assert await document_marks.served_mark_namespaces(ORG, names, REPO, ch=hidden) == []
    assert (
        await document_marks.served_event_namespaces(
            ORG, names, REPO, first=OPENED, last=CLOSED, ch=hidden
        )
        == []
    )


@pytest.mark.parametrize(
    ("withheld", "answer"),
    [
        (frozenset(), ANSWER),
        (frozenset({"b.md"}), ONE_SERVED),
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


@pytest.mark.parametrize(
    "removals",
    [{"unheld": {NS: (REMOVAL,)}}, {}],
    ids=["a removal it does not hold", "every removal held"],
)
async def test_a_shadow_mark_whose_episode_is_served_counts_only_with_its_document(
    monkeypatch: pytest.MonkeyPatch, removals: dict[str, Any]
) -> None:
    """A shadow document the caller's labels hide, whose marks' episodes carry a set it
    reads. Fails when a count or a judgement of the names takes its marks or events, as it
    does when rows under a shadow's name skip the document check (`_admitted_documents`):
    the world with it answers as the world without it."""
    _loads(monkeypatch, **removals)
    answers = []
    for docs in ([SERVED[0]], [SERVED[0], REPLACED]):
        ch = LocalCH(*_world(docs, episodes=REPLACED_EPISODES))
        marks = await document_marks.served_mark_namespaces(ORG, [NS, SHADOW], REPO, ch=ch)
        events = await document_marks.served_event_namespaces(
            ORG, [NS, SHADOW], REPO, first=OPENED, last=CLOSED, ch=ch
        )
        answers.append((await _counts(ch), marks, events))
    assert answers[0] == answers[1] == (ONE_SERVED, [NS], [NS])


@pytest.mark.parametrize(
    "docs",
    [SERVED, [*SERVED, HIDDEN_DOCS[0]]],
    ids=["served documents alone", "with a hidden document in the shadow"],
)
async def test_a_scope_that_keeps_the_target_whole_counts_the_shadow_marks_it_serves(
    monkeypatch: pytest.MonkeyPatch, docs: Any
) -> None:
    """A caller that holds every removal of the target and reads one of its shadow's sets.
    Fails when a hidden shadow document's marks or events count, or a served one's do
    not."""
    _loads(monkeypatch)
    assert await _counts(LocalCH(*_world(docs))) == ANSWER


# Documents under NS, each with an open code mark in REPO, a mark opened on OPENED and a
# part closed on CLOSED: more than three granules of each table.
BULK = 30_000
BULK_ROWS = [
    "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
    " content_sha256, label_set_id, reach_removed, ingested_at)"
    f" SELECT '{ORG}', '{NS}', concat('bulk/', toString(number), '.md'), 't', 'text', 1, 'h',"
    f" 0, [], toDateTime('2026-03-01 12:00:00', 'UTC') FROM numbers({BULK})",
    "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
    " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
    " oldest_alarm_at, changed_at, version)"
    f" SELECT '{ORG}', '{NS}', concat('bulk/', toString(number), '.md'), 's', 'code',"
    f" generateUUIDv4(number), ['Guide', 's'], ['{REPO}'], 'changed', 0, 0,"
    " toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3),"
    f" toDateTime64('2026-03-01 09:00:00', 3), 1 FROM numbers({BULK})",
    "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
    " mark_id, at, cause, event, opened_at, channel, state, how, closer)"
    f" SELECT '{ORG}', '{REPO}', e.1, '{NS}', concat('bulk/', toString(number), '.md'),"
    " generateUUIDv4(number), toDateTime64(e.1, 3) + INTERVAL 10 HOUR, 'code', e.2,"
    f" toDateTime64('{OPENED} 10:00:00', 3), 'inline', 'changed', 'text_changed', 'person'"
    f" FROM numbers({BULK})"
    f" ARRAY JOIN [(toDate('{OPENED}'), 'opened'), (toDate('{CLOSED}'), 'part_closed')] AS e",
]


async def _reads(setup: list[str]) -> tuple[tuple[Any, ...], list[int]]:
    """Every count inspect reads of NS and REPO after `setup`, and the rows each of their
    statements reads."""
    ch = RecordedCH(*setup)
    answer = await _counts(ch)
    return answer, [summarized(setup, sql, p)[1]["read_rows"] for sql, p, _ in ch.answers]


async def test_the_document_check_reads_no_row_of_a_target_the_scope_keeps_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a scope that keeps NS whole and reads one set of its shadow, each count's
    statement reads the rows the plain filter of NS reads and, beyond them, fewer than NS
    holds: NS passes by its name, and the document check reads neither NS's rows again
    nor its documents. Fails when a statement reads NS's rows a second time, as it does
    when the check reads the addresses of every name."""

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    setup = [*_world([SERVED[1]]), *BULK_ROWS]
    _loads(monkeypatch)
    answer, reads = await _reads(setup)
    assert answer == (
        BULK + 1,
        {OPENED: (BULK + 2, 0), CLOSED: (0, 1)},
        {"code.changed": BULK + 1},
        [("text_changed", "person", BULK + 1)],
        BULK + 1,
    )
    monkeypatch.setattr(label_scope, "_loader", plain)
    _, whole = await _reads(setup)
    assert len(reads) == len(whole) == 5
    for read, read_plain in zip(reads, whole, strict=True):
        assert BULK <= read_plain <= read < read_plain + BULK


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
    [
        (SERVED, [NS, SHADOW]),
        ([SERVED[1]], [SHADOW]),
        ([SERVED[1], HIDDEN_DOCS[1]], [SHADOW]),
        (HIDDEN_DOCS, []),
    ],
    ids=[
        "served documents",
        "a served document in the shadow",
        "a served document in the shadow beside a hidden one",
        "hidden documents alone",
    ],
)
async def test_a_trend_candidate_is_kept_only_for_an_event_the_scope_serves(
    docs: Any, kept: list[str]
) -> None:
    """A name the trend's pages hold, a namespace's own or its shadow's, counts toward the
    cap of 200 only when it holds an event in the days that the scope serves under that
    name: fails when a name whose events are all of hidden documents is kept, or a
    shadow's name whose served event is stored there is dropped."""
    found = await document_marks.served_event_namespaces(
        ORG, [NS, SHADOW], REPO, first=OPENED, last=CLOSED, ch=LocalCH(*_world(docs))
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


# H: a document under NS's own name that the caller's labels hide, with its marks and
# events.
HIDDEN_OWN = ("h.md", 0, (REMOVAL,))


@pytest.mark.parametrize(
    "removals",
    [{"unheld": {NS: (REMOVAL,)}}, {"summary_unread": True}],
    ids=["a removal it does not hold", "removals unread"],
)
async def test_a_hidden_document_under_the_namespaces_name_decides_nothing(
    monkeypatch: pytest.MonkeyPatch, removals: dict[str, Any]
) -> None:
    """NS's only served document is stored in its shadow. Inspect's candidates are read
    from the pages of names (`MarkNamespaces.of`), gated as the gate gates them, which
    refuses a shadow's name, and then counted. Fails when the world with a hidden document
    under NS's own name answers otherwise than the world without it, or when NS is not a
    candidate with its served shadow document's counts."""
    _loads(monkeypatch, **removals)

    async def readable(page: list[str]) -> list[str]:
        return [ns for ns in page if not naming.is_shadow(ns)]

    monkeypatch.setattr(marks_read, "_namespace_reader", lambda org: readable)
    answers = []
    for docs in ([SERVED[1]], [SERVED[1], (NS, *HIDDEN_OWN)]):
        ch = LocalCH(*_world(docs))
        monkeypatch.setattr(document_marks, "_default_client", lambda ch=ch: ch)
        shared = marks_read.MarkNamespaces(ORG, op="knowledge.inspect")
        holding, active = await shared.of(REPO, first=OPENED, last=CLOSED)
        open_now = await document_marks.repo_open_count(ORG, holding, REPO, ch=ch)
        events = await document_marks.daily_events(
            ORG, active, REPO, first=OPENED, last=CLOSED, ch=ch
        )
        parts, open_old = await document_marks.precision_counts(
            ORG, REPO, holding, since=SINCE, ch=ch
        )
        closed = sorted((r["how"], r["closer"], int(r["closed"])) for r in parts)
        answers.append((holding, active, open_now, events, closed, open_old))
    assert answers[0] == answers[1]
    assert answers[0] == (
        [NS],
        [NS],
        1,
        {OPENED: (2, 0), CLOSED: (0, 1)},
        [("text_changed", "person", 1)],
        1,
    )
