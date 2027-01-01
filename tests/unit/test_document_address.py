"""`sources.document_address` and `document_addresses_in`: a value a person pastes (a
Drive or Slack link, another form of an address) resolved to the one stored document
of the namespace it names, live or a tombstone in its restore window. The keyed head
read and the team-id read are faked; every call is recorded."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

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
