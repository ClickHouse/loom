"""`sources.document_address` and `document_addresses_in`: a value a person pastes (a
Drive or Slack link, another form of an address) resolved to the one stored document
of the namespace it names, live or a tombstone in its restore window. The keyed head
read and the team-id read are faked; every call is recorded. With them, how the label
check of a read that answers from a deleted head (`documents.label_hidden` and
`known_uris`) judges the tombstone a labelled write leaves when it moves a document
into the derived shadow."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope
from server.knowledge.app import sources
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "legal"
TEAM, CHANNEL, FILE = "T0123ABCD", "C0123ABCD", "1FiLeIdOfADocument_x"
EDIT = f"https://docs.google.com/document/d/{FILE}/edit"
PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p1701234567123456"
THREAD = f"slack://{TEAM}/{CHANNEL}/1701234567.123456"
DAY = f"slack://{TEAM}/{CHANNEL}/day/2023-11-29"


class _Store:
    """Stored heads by address, `None` for a live one and the days since its delete for
    a tombstone; each head read and team read recorded."""

    def __init__(self, heads: dict[str, int | None], teams: tuple[str, ...] = (TEAM,)) -> None:
        self.heads = heads
        self.teams = teams
        self.head_reads: list[list[str]] = []
        self.team_reads = 0

    async def head_facts(self, org: str, namespace: str, uris: list[str], **_: Any) -> dict:
        assert (org, namespace) == (ORG, NS)
        self.head_reads.append(list(uris))
        now = naive_utc_now()
        return {
            u: {
                "version": 1,
                "superseded_at": None if (age := self.heads[u]) is None else now - timedelta(age),
            }
            for u in uris
            if u in self.heads
        }

    async def slack_team_ids(self, org: str, namespace: str) -> tuple[str, ...]:
        self.team_reads += 1
        return self.teams


@pytest.fixture()
def stored(monkeypatch: pytest.MonkeyPatch):
    def install(heads: dict[str, int | None], teams: tuple[str, ...] = (TEAM,)) -> _Store:
        store = _Store(heads, teams)
        monkeypatch.setattr(documents_repo, "head_facts", store.head_facts)
        monkeypatch.setattr(sources.store, "slack_team_ids", store.slack_team_ids)
        return store

    return install


async def test_a_sharing_link_resolves_to_the_stored_form(stored) -> None:
    store = stored({EDIT: None})
    view = f"https://docs.google.com/document/d/{FILE}/view?usp=sharing"
    assert await sources.document_address(ORG, NS, view) == EDIT
    assert await sources.document_address(ORG, NS, EDIT) == EDIT
    assert store.team_reads == 0  # no Slack link, no team read


async def test_a_permalink_names_its_thread_before_its_day(stored) -> None:
    """Fails when the channel-day wins over the thread the person pointed at, or when a
    channel-day alone is not found."""
    stored({THREAD: None, DAY: None})
    assert await sources.document_address(ORG, NS, PERMALINK) == THREAD
    store = stored({DAY: None})
    assert await sources.document_address(ORG, NS, PERMALINK) == DAY
    assert store.team_reads == 1


async def test_a_tombstone_resolves_only_inside_its_restore_window(stored) -> None:
    stored({EDIT: 10})
    assert await sources.document_address(ORG, NS, EDIT) == EDIT
    stored({EDIT: 90})
    assert await sources.document_address(ORG, NS, EDIT) is None


async def test_a_value_naming_nothing_resolves_to_none(stored) -> None:
    stored({})
    assert await sources.document_address(ORG, NS, PERMALINK) is None


async def test_several_values_share_one_head_read_and_one_team_read(stored) -> None:
    """Fails when each value reads heads or teams on its own: one read over the union of
    every value's candidates, answers keyed by each value as given."""
    store = stored({EDIT: None, THREAD: None})
    drive = f"https://drive.google.com/file/d/{FILE}/view"
    values = [f" {EDIT}?usp=sharing", PERMALINK, drive]
    found = await sources.document_addresses_in(ORG, NS, values)
    assert found == {values[0]: EDIT, PERMALINK: THREAD, drive: None}
    assert store.team_reads == 1
    [read] = store.head_reads
    assert {EDIT, THREAD, DAY, drive, f"https://drive.google.com/file/d/{FILE}/edit"} <= set(read)


async def test_a_long_list_slices_the_head_read_and_reads_teams_once(stored) -> None:
    store = stored({})
    values = [f"{PERMALINK}?n={n:04d}&utm={'x' * 150}" for n in range(500)]
    found = await sources.document_addresses_in(ORG, NS, values)
    assert set(found) == set(values) and not any(found.values())
    assert store.team_reads == 1
    assert len(store.head_reads) > 1  # one parameter carries at most 64 KiB
    # each value, the permalink without its query, and its thread and day
    assert len({u for read in store.head_reads for u in read}) == 500 + 3


# A removal entry of another namespace, which a scope that does not hold it leaves out once
# it lapsed (`label_scope.removals_admit`).
LAPSED = "elsewhere#0:dropped"


async def test_a_form_the_caller_s_labels_hide_holds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under a label scope, a form whose newest row carries a removal entry the
    scope does not hold resolves or keeps a later form from resolving; when values whose
    forms are hidden are read in other statements than values whose forms hold nothing;
    or when a call with no scope leaves a row out or sends the label read. The rows are
    judged by the real label read (`documents.label_hidden`) over one faked keyed read."""
    rows: dict[str, list[str]] = {}  # address: the removal entries of its newest row
    sent: list[tuple[tuple[str, ...], list[str]]] = []

    async def newest(
        org: str,
        namespace: str,
        uris: list[str],
        include_superseded: bool,
        ch: Any,
        columns: tuple[str, ...] = (),
        own_write: bool = False,
    ) -> dict[str, dict[str, Any]]:
        assert (org, namespace) == (ORG, NS)
        sent.append((tuple(columns), sorted(uris)))
        return {
            u: {"source_uri": u, "version": 1, "superseded_at": None, "reach_removed": rows[u]}
            for u in uris
            if u in rows
        }

    async def teams(org: str, namespace: str) -> tuple[str, ...]:
        return (TEAM,)

    monkeypatch.setattr(documents_repo, "_newest", newest)
    monkeypatch.setattr(sources.store, "slack_team_ids", teams)
    hiding = LabelScope(targets=(NS,), unheld={NS: (LAPSED,)})
    values = [PERMALINK, EDIT]

    async def resolved(scope: LabelScope | None) -> tuple[dict[str, str | None], list[Any]]:
        sent.clear()
        return await sources.document_addresses_in(ORG, NS, values, scope=scope), list(sent)

    nothing, read_on_nothing = await resolved(hiding)
    assert nothing == {PERMALINK: None, EDIT: None}
    rows.update({THREAD: [LAPSED], DAY: [LAPSED], EDIT: [LAPSED]})
    assert await resolved(hiding) == (nothing, read_on_nothing)
    assert len(read_on_nothing) == 2  # the heads, then the labels of every form
    rows[DAY] = []  # the thread hidden, its day not: the permalink names the day
    assert (await resolved(hiding))[0] == {PERMALINK: DAY, EDIT: None}
    found, read = await resolved(None)
    assert found == {PERMALINK: THREAD, EDIT: EDIT} and len(read) == 1


async def test_a_value_s_forms_read_no_document(stored) -> None:
    """Fails when `document_address_forms` reads a document, or the team ids for a value
    that is no Slack message link, or answers a form `document_addresses_in` may resolve
    to outside a value's forms, or its typed value anywhere but first."""
    store = stored({THREAD: None})
    view = f"https://docs.google.com/document/d/{FILE}/view?usp=sharing"
    plain = await sources.document_address_forms(ORG, NS, [view, "docs://payroll.pdf"])
    assert plain == {
        view: [view, view.split("?")[0], EDIT],  # the link without its query is the /view form
        "docs://payroll.pdf": ["docs://payroll.pdf"],
    }
    assert (store.team_reads, store.head_reads) == (0, [])
    forms = await sources.document_address_forms(ORG, NS, [PERMALINK])
    assert forms == {PERMALINK: [PERMALINK, THREAD, DAY]}
    assert (store.team_reads, store.head_reads) == (1, [])
    assert await sources.document_address(ORG, NS, PERMALINK) in forms[PERMALINK]


SHADOW = naming.shadow_of(NS)
# The label set a labelled write stored a document under in the derived shadow, and another
# set of that shadow.
MOVED_SET, OTHER_SET = 7, 3
_PLAIN = {"version": 1, "label_set_id": 0, "reach_removed": [], "input_namespaces": []}


def _moved_world(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[Any]]:
    """Rows by (name, address), each the newest there, read by a faked keyed read of either
    name, and the heads of the namespace read from them; every read sent recorded. The org
    may hold labelled rows."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    sent: list[Any] = []

    async def newest(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        sent.append(("labels", namespace, sorted(uris)))
        return {u: {"source_uri": u, **r} for u in uris if (r := rows.get((namespace, u)))}

    async def head_facts(org: str, namespace: str, uris: list[str], **_: Any) -> dict:
        sent.append(("heads", namespace, sorted(uris)))
        return {u: dict(r) for u in uris if (r := rows.get((namespace, u)))}

    async def teams(org: str, namespace: str) -> tuple[str, ...]:
        return (TEAM,)

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(documents_repo, "_newest", newest)
    monkeypatch.setattr(documents_repo, "head_facts", head_facts)
    monkeypatch.setattr(sources.store, "slack_team_ids", teams)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    return rows, sent


def _move(rows: dict[tuple[str, str], dict[str, Any]], uri: str) -> None:
    """A labelled write over the namespace's live document at `uri`: the document is stored
    in the shadow under `MOVED_SET`, and its tombstone under the namespace carries no label."""
    rows[(NS, uri)] = {**_PLAIN, "superseded_at": naive_utc_now() - timedelta(days=1)}
    rows[(SHADOW, uri)] = {
        **_PLAIN,
        "version": 2,
        "label_set_id": MOVED_SET,
        "input_namespaces": ["elsewhere"],
        "superseded_at": None,
    }


@pytest.mark.parametrize("unheld", [(), (LAPSED,)], ids=["holds every entry", "lacks one"])
async def test_a_form_a_labelled_write_moved_into_the_shadow_holds_nothing_for_its_non_readers(
    monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]
) -> None:
    """Fails when a form whose document a labelled write moved into the derived shadow, under
    a label set the caller does not read, resolves through the tombstone the move left under
    the namespace, or keeps a later form from resolving: that tombstone carries no label, and
    judged by its removal entries alone it is a deleted document in its restore window. The
    live row under the shadow outranks it, so the form holds nothing, with the same reads as
    a form that never held a document. A caller who reads the set still resolves the form."""
    rows, sent = _moved_world(monkeypatch)
    values = [PERMALINK, EDIT]

    async def resolved(sets: tuple[int, ...]) -> tuple[dict[str, str | None], list[Any]]:
        scope = LabelScope(targets=(NS,), unheld={NS: unheld}, shadows={SHADOW: sets})
        sent.clear()
        return await sources.document_addresses_in(ORG, NS, values, scope=scope), list(sent)

    rows[(NS, DAY)] = {**_PLAIN, "superseded_at": None}
    never = await resolved((OTHER_SET,))
    assert never[0] == {PERMALINK: DAY, EDIT: None}
    _move(rows, THREAD)
    _move(rows, EDIT)
    assert await resolved((OTHER_SET,)) == never
    assert {s[:2] for s in never[1]} == {("heads", NS), ("labels", NS), ("labels", SHADOW)}
    found, _ = await resolved((OTHER_SET, MOVED_SET))
    assert found == {PERMALINK: THREAD, EDIT: EDIT}


_LIVE = {**_PLAIN, "superseded_at": None}
_GONE = {**_PLAIN, "superseded_at": datetime(2030, 1, 1)}
_SHADOW_LIVE = {**_LIVE, "version": 2, "label_set_id": MOVED_SET}
_SHADOW_GONE = {**_GONE, "version": 2, "label_set_id": MOVED_SET}
# Another person's kept version of the document, in a set the caller does not read.
_KEPT = {**_SHADOW_LIVE, "input_namespaces": [label_scope.kept_entry("someone@acme.test")]}


@pytest.mark.parametrize(
    ("under_target", "under_shadow", "hidden"),
    [
        (_GONE, _SHADOW_LIVE, True),  # moved into the shadow
        (_GONE, _SHADOW_GONE, True),  # moved, then deleted there
        (None, _SHADOW_LIVE, True),  # stored in the shadow alone
        (_LIVE, _KEPT, False),  # a shared document beside another person's kept version
        ({**_GONE, "version": 3}, _SHADOW_GONE, False),  # moved back, then deleted
        ({**_LIVE, "reach_removed": [LAPSED]}, None, True),  # a removal the caller lacks
        # moved, its tombstone carrying a removal the caller lacks, into a set it reads
        ({**_GONE, "reach_removed": [LAPSED]}, {**_SHADOW_LIVE, "label_set_id": OTHER_SET}, True),
        (_GONE, _KEPT, False),  # deleted while another person kept a version
        (_GONE, None, False),  # deleted under the namespace
        (None, None, False),  # never held anything
    ],
    ids=[
        "moved",
        "moved then deleted",
        "shadow alone",
        "kept beside shared",
        "moved back then deleted",
        "removal entry",
        "moved with a removal entry",
        "kept by another person",
        "deleted",
        "nothing",
    ],
)
async def test_label_hidden_judges_a_tombstone_by_the_shadow_row_that_outranks_it(
    monkeypatch: pytest.MonkeyPatch,
    under_target: dict[str, Any] | None,
    under_shadow: dict[str, Any] | None,
    hidden: bool,
) -> None:
    """Fails when `documents.label_hidden` with `deleted_heads` judges a source of the
    namespace otherwise than by its newest row there and by its rows under both names, live
    ones first (`label_scope.judged_rows`), each hiding it, where another person's kept
    version the condition leaves out decides nothing; or when the statements it sends
    depend on what the names hold. Without `deleted_heads` it judges the namespace's row
    alone."""
    rows, sent = _moved_world(monkeypatch)
    if under_target is not None:
        rows[(NS, EDIT)] = under_target
    if under_shadow is not None:
        rows[(SHADOW, EDIT)] = under_shadow
    scope = LabelScope(targets=(NS,), unheld={NS: (LAPSED,)}, shadows={SHADOW: (OTHER_SET,)})
    found = await documents_repo.label_hidden(ORG, NS, [EDIT], scope=scope, deleted_heads=True)
    assert found == ({EDIT} if hidden else set())
    assert sent == [("labels", NS, [EDIT]), ("labels", SHADOW, [EDIT])]
    sent.clear()
    alone = await documents_repo.label_hidden(ORG, NS, [EDIT], scope=scope)
    assert alone == (
        {EDIT} if under_target is not None and under_target["reach_removed"] else set()
    )
    assert sent == [("labels", NS, [EDIT])]


async def test_an_org_with_no_labelled_row_sends_no_read_of_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `label_hidden` with `deleted_heads` reads either name in an org that holds
    no labelled row, under a scope that leaves no row of the namespace out, or reads the
    derived shadow there under a scope that leaves rows out: no labelled write moved a
    document into the shadow, and the namespace's own rows decide."""
    rows, sent = _moved_world(monkeypatch)

    async def none_possible(org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_labels_possible", none_possible)
    rows[(NS, EDIT)] = _GONE
    keeps = LabelScope(targets=(NS,))
    assert (
        await documents_repo.label_hidden(ORG, NS, [EDIT], scope=keeps, deleted_heads=True) == set()
    )
    assert sent == []
    leaves = LabelScope(targets=(NS,), unheld={NS: (LAPSED,)})
    assert (
        await documents_repo.label_hidden(ORG, NS, [EDIT], scope=leaves, deleted_heads=True)
        == set()
    )
    assert sent == [("labels", NS, [EDIT])]


@pytest.mark.parametrize("name", ["acl-" + "0" * 24, "crs-" + "0" * 24], ids=["mirror", "code"])
async def test_a_reserved_name_is_judged_by_its_own_row_alone(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when `label_hidden` with `deleted_heads` reads a second name for a mirror or a
    code store: no labelled write moves a document out of one, so its own row decides, as
    without the flag."""
    rows, sent = _moved_world(monkeypatch)
    rows[(name, EDIT)] = {**_GONE, "reach_removed": [LAPSED]}
    scope = LabelScope(targets=(name,), unheld={name: (LAPSED,)})
    hidden = await documents_repo.label_hidden(ORG, name, [EDIT], scope=scope, deleted_heads=True)
    assert (hidden, sent) == ({EDIT}, [("labels", name, [EDIT])])


@pytest.mark.parametrize("reads_set", [False, True], ids=["set unread", "set read"])
async def test_a_count_of_known_documents_does_not_know_one_a_labelled_write_moved_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, reads_set: bool
) -> None:
    """Fails when `documents.known_uris`, whose callers count deleted documents too, knows
    an address by the tombstone a labelled write left under the namespace when it moved
    the document into the derived shadow under a set the caller does not read, where an
    address that never held a document is unknown, or when the reads differ between the
    two. A caller who reads the set knows the address."""
    rows, sent = _moved_world(monkeypatch)
    sets = (OTHER_SET, MOVED_SET) if reads_set else (OTHER_SET,)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: sets})

    monkeypatch.setattr(label_scope, "_loader", load)
    never = await documents_repo.known_uris(ORG, NS, [EDIT]), list(sent)
    sent.clear()
    _move(rows, EDIT)
    moved = await documents_repo.known_uris(ORG, NS, [EDIT]), list(sent)
    assert (never[0], moved[0]) == (set(), {EDIT} if reads_set else set())
    assert moved[1] == never[1] == [("labels", NS, [EDIT]), ("labels", SHADOW, [EDIT])]
