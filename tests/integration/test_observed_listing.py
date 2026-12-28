"""An observed source's listing tables through the store, against the ClickHouse at
LOOM_CH_HOST: the current listings read back grouped by address hold each presenting
person's `complete_pass` alone, as their latest row names it, for a source of ten
thousand presenters too, each address with its set's id; a new listing's dropped
addresses are those the last one held; a presenter set is known in the mirror that
interned it alone; and a pass deletes the listings no presenter row names. Then the
source's sync turns in this process, on a kind fake that lists each person's own pages,
over every real store: each page is stored once under its presenter set, a page nobody
lists any more is written unread until a pass whose fetches all ran retires it, a page
given up is not fetched again at its revision, and once nobody presents every copy is
retired.

A defect these fail on: an address read from a stopped or waiting person's listing, from
an older pass or an older version of a presenter row, or from another source; a read
that sends the presenters' pointers with the statement, which a large source outgrows;
a dropped address the new listing still holds; a set taken as interned in another
mirror; a delete the replicated table refuses, or one that takes a listing a row still
names or one begun since the pass started; a copy whose stored list names other than its
item's set, or a set the mirror does not hold; a copy nobody lists left readable, or
retired by a pass that left a fetch for later; a given-up page fetched at every pass;
and a copy kept once nobody presents. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import notion
from server.core import instances
from server.core.ch import get_client, sequential_reads
from server.knowledge.app import connected_accounts, notion_paths, observed_listing, source_sync
from server.knowledge.app import presenters as presenting
from server.knowledge.domain import access_list, observed
from server.knowledge.domain.kinds import ListedItem, NativeDocument
from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource, source_id_tag
from server.knowledge.store import presenters
from server.knowledge.store import sources as source_store
from tests.integration._delegation import add_namespace
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import mirrored_sources_on, unique_org

NS = "support"
ADA, BOB, CAT, DEE = "ada@example.com", "bob@example.com", "cat@example.com", "dee@example.com"


def _row(org: str, source_id: str, person: str, **over: Any) -> presenters.PresenterRow:
    row = presenters.presenter_row(
        org,
        NS,
        source_id,
        person,
        connection_id=f"conn-{person.split('@')[0]}",
        consented_at=datetime.now(UTC),
        notice_version=observed.NOTICE_VERSION,
        version=1,
    )
    return dataclasses.replace(row, first_listing_state="complete", **over)


def _listed(
    org: str, source_id: str, person: str, pass_id: str, address: str, minute: int = 0
) -> presenters.ListingRow:
    # Listed now: a row past the table's TTL could leave before the read.
    at = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=minute)
    return presenters.ListingRow(org, NS, source_id, person, pass_id, address, at, at)


def test_the_current_listings_hold_each_presenting_person_s_latest_pass_alone(
    ch_client: Any,
) -> None:
    org = unique_org("observed-current")
    wiki, other = (str(uuid.uuid4()) for _ in range(2))
    presenting = observed.PresenterState.PRESENTING.value
    rows = [
        # ada's older row named p0; her latest names p1
        _row(org, wiki, ADA, state=presenting, complete_pass="p0"),
        _row(org, wiki, ADA, state=presenting, complete_pass="p1", version=2),
        _row(org, wiki, BOB, state=presenting, complete_pass="p2"),
        _row(org, wiki, CAT, state=observed.PresenterState.STOPPED.value, complete_pass="p3"),
        _row(org, wiki, DEE, state=observed.PresenterState.WAITING.value, complete_pass="p4"),
    ]
    listing = [
        _listed(org, wiki, BOB, "p2", "https://example.com/a", minute=1),
        _listed(org, wiki, ADA, "p1", "https://example.com/a", minute=5),
        _listed(org, wiki, ADA, "p1", "https://example.com/b", minute=2),
        _listed(org, wiki, ADA, "p0", "https://example.com/c"),
        _listed(org, wiki, CAT, "p3", "https://example.com/c"),
        _listed(org, wiki, DEE, "p4", "https://example.com/c"),
        _listed(org, other, ADA, "p1", "https://example.com/d"),
    ]

    async def scenario() -> list[observed.ListedAddress]:
        await presenters.write(rows)
        await presenters.write_listing(listing)
        return await presenters.current_addresses(org, wiki)

    found = run(scenario)
    assert [(f.address, f.presenters, f.first) for f in found] == [
        ("https://example.com/a", (ADA, BOB), BOB),
        ("https://example.com/b", (ADA,), ADA),
    ]
    assert found[0].edited_at == listing[1].edited_at
    assert [f.set_id for f in found] == [
        observed.presenter_set_id([ADA, BOB]),
        observed.presenter_set_id([ADA]),
    ]


def test_one_item_ten_thousand_presenters_list_reads_back_as_one_address(
    ch_client: Any,
) -> None:
    org = unique_org("observed-wide")
    wiki = str(uuid.uuid4())
    people = [f"person-{n:05d}@example.com" for n in range(10_000)]
    presenting = observed.PresenterState.PRESENTING.value

    async def scenario() -> list[observed.ListedAddress]:
        await presenters.write(
            [_row(org, wiki, p, state=presenting, complete_pass=f"pass-{p}") for p in people]
        )
        await presenters.write_listing(
            [_listed(org, wiki, p, f"pass-{p}", "https://example.com/shared") for p in people]
        )
        return await presenters.current_addresses(org, wiki)

    [found] = run(scenario)
    assert found.address == "https://example.com/shared"
    assert found.presenters == tuple(people)


def test_a_new_listing_s_dropped_addresses_are_those_the_last_one_held(
    ch_client: Any,
) -> None:
    org = unique_org("observed-dropped")
    wiki = str(uuid.uuid4())
    listing = [
        *(_listed(org, wiki, ADA, "p1", f"https://example.com/{a}") for a in "abc"),
        _listed(org, wiki, ADA, "p2", "https://example.com/b"),
        _listed(org, wiki, BOB, "p1", "https://example.com/z"),
    ]

    async def scenario() -> tuple[list[str], list[str]]:
        await presenters.write_listing(listing)
        everything = await presenters.dropped_addresses(
            org, wiki, ADA, before="p1", now="p2", limit=10
        )
        after = await presenters.dropped_addresses(
            org, wiki, ADA, before="p1", now="p2", after=everything[0], limit=10
        )
        return everything, after

    everything, after = run(scenario)
    assert everything == ["https://example.com/a", "https://example.com/c"]
    assert after == ["https://example.com/c"]


def test_a_presenter_set_is_known_in_the_mirror_that_interned_it_alone(
    ch_client: Any,
) -> None:
    org = unique_org("observed-sets")
    mirror, elsewhere = (f"acl-{uuid.uuid4().hex[:24]}" for _ in range(2))
    ours, theirs = observed.presenter_set_id([ADA, BOB]), observed.presenter_set_id([CAT])

    async def scenario() -> tuple[set[str], set[str]]:
        await presenters.write_sets(org, mirror, {ours: [BOB, ADA]}, at=datetime.now(UTC))
        await presenters.write_sets(org, elsewhere, {theirs: [CAT]}, at=datetime.now(UTC))
        return (
            await presenters.known_sets(org, mirror, [ours, theirs]),
            await presenters.known_sets(org, elsewhere, [ours]),
        )

    assert run(scenario) == ({ours}, set())


def test_a_pass_deletes_the_listings_no_presenter_row_names(ch_client: Any) -> None:
    org = unique_org("observed-superseded")
    wiki, other = (str(uuid.uuid4()) for _ in range(2))
    presenting = observed.PresenterState.PRESENTING.value
    rows = [
        _row(org, wiki, ADA, state=presenting, complete_pass="p1"),
        _row(org, wiki, BOB, state=observed.PresenterState.WAITING.value, complete_pass="p2"),
        _row(org, wiki, CAT, state=observed.PresenterState.STOPPED.value, complete_pass="p3"),
    ]
    listing = [
        _listed(org, wiki, ADA, "p0", "https://example.com/a"),  # replaced by p1
        _listed(org, wiki, ADA, "p1", "https://example.com/a"),
        _listed(org, wiki, BOB, "p2", "https://example.com/b"),
        _listed(org, wiki, CAT, "p3", "https://example.com/c"),  # a stopped person's
        _listed(org, wiki, ADA, "p4", "https://example.com/a", minute=20),  # since the pass
        _listed(org, other, ADA, "p0", "https://example.com/a"),
    ]

    async def scenario() -> int:
        await presenters.write(rows)
        await presenters.write_listing(listing)
        before = datetime.now(UTC) + timedelta(minutes=10)
        return await presenters.delete_superseded(org, wiki, before=before)

    def left() -> list[tuple[str, str]]:
        found = ch_client.query(
            f"SELECT source_id, pass_id FROM {presenters.LISTING_TABLE} "
            "WHERE org = {org:String} ORDER BY source_id = {id:String}, pass_id",
            parameters={"org": org, "id": wiki},
        )
        return [("wiki" if sid == wiki else "other", pass_id) for sid, pass_id in found.result_rows]

    kept = [("other", "p0"), ("wiki", "p1"), ("wiki", "p2"), ("wiki", "p4")]
    assert run(scenario) == 2
    wait_until(lambda: left() == kept, description="the superseded listings deleted")


# -- the source's turns over every real store -------------------------------------------

EDITED = datetime(2026, 3, 1, 9, tzinfo=UTC)


def _page(n: int) -> str:
    return f"https://www.notion.so/Page-{n:032x}"


@dataclasses.dataclass
class _Pages:
    """The kind fake: the pages each person's own account opens, every one at EDITED,
    and the pages fetched, in order; a fetch of a page in `too_large` raises as the page
    store's does past its size bound. Its errors, its stale reads and its ids are the
    page store's own (`notion_paths.PageStoreListing`)."""

    opens: dict[str, list[int]]
    too_large: frozenset[int] = frozenset()
    fetched: list[int] = dataclasses.field(default_factory=list)
    complete_enumeration: bool = True
    page_size: int = 100
    documented: Any = notion.DOCUMENTED
    failure_of = staticmethod(notion_paths.PageStoreListing.failure_of)
    refetch = staticmethod(notion_paths.PageStoreListing.refetch)
    item_id = staticmethod(notion_paths.page_id_of)

    async def list_for(self, presenter_conn: Any) -> AsyncIterator[ListedItem]:
        for n in self.opens.get(presenter_conn.person, []):
            yield ListedItem(_page(n), EDITED)

    async def lookup(self, presenter_conn: Any, address: str) -> bool:
        return False

    def private_to_one(self, item: ListedItem) -> bool | None:
        return None

    async def fetch(self, presenter_conn: Any, address: str) -> observed.Fetched:
        n = int(address.rsplit("-", 1)[1], 16)
        self.fetched.append(n)
        if n in self.too_large:
            raise notion.TooLarge(f"page {n}: too_large")
        doc = NativeDocument(
            source_uri=address,
            item_id=str(notion_paths.page_id_of(address)),
            title=f"Page {n}",
            text=f"The text of page {n}.",
            link=address,
            tags=(),
            revision=EDITED.isoformat(),
            ingested_format="markdown",
            modified_at=EDITED,
            created_at=None,
            author="",
            author_kind="person",
            status="current",
            item_type="other_document",
            turn_map=None,
            access=None,
            counts={},
        )
        return observed.Fetched(doc)


@pytest.mark.usefixtures("ch_target_required")
def test_the_source_s_turns_store_each_page_once_under_its_set_and_retire_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four turns of an observed source as a sync pass runs them, every presenter due at
    each. The first stores each page once, its list naming the set of the presenters
    that list it, the set interned in the mirror, and gives up a page past the size
    bound. At the second bob has left: the page he alone listed is written unread, and
    with no room for ada's new page nothing is retired. The third fetches that page,
    retires bob's and leaves the given-up page unfetched, its wait kept. Once nobody
    presents, the fourth retires every copy and drops that wait."""
    tag = uuid.uuid4().hex[:6]
    org, ns = unique_org("observed-turns"), f"wiki-{tag}"
    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name="team-wiki",
        kind="notion",
        source_id=str(uuid.uuid4()),
        access=OBSERVED_ACCESS,
    )
    kind = _Pages({ADA: [1, 2, 3], BOB: [2, 4]}, too_large=frozenset({3}))
    standing = {ADA: True, BOB: True}

    async def still(src: Any, row: presenters.PresenterRow) -> bool | None:
        return standing[row.person]

    async def account(src: Any, person: str, connection_id: str, **_: Any) -> Any:
        return SimpleNamespace(person=person)

    async def every_process_lists(migration: int) -> bool:
        return True

    mirrored_sources_on(monkeypatch)
    monkeypatch.setattr(observed_listing, "adapter_for", lambda src: kind)
    monkeypatch.setattr(observed_listing, "cadence_of", lambda src: 0)
    monkeypatch.setattr(presenting, "still_presents", still)
    monkeypatch.setattr(connected_accounts, "presenter_access", account)
    monkeypatch.setattr(instances, "fleet_at_cached", every_process_lists)

    async def turn(left: int) -> source_sync.TurnResult:
        stored = await source_store.get_source(org, ns, src.name)
        assert stored is not None
        pass_ = source_sync.Pass(budget=source_sync._budget(), left=left)
        ended = await source_sync._sync_one(stored, pass_, source_sync.PassResult())
        assert ended is not None and ended.status == "ok", (ended.error, ended.note)
        return ended

    async def copies(mirror: str) -> dict[int, access_list.AccessList]:
        """Each live copy's list, by page."""
        with sequential_reads():
            found = await source_store.every_copy(org, mirror, source_id_tag(src.source_id))
        page = {c["source_uri"]: int(c["file_id"].replace("-", ""), 16) for c in found}
        return {page[c["source_uri"]]: access_list.from_json(c["access_json"]) for c in found}

    def set_of(*people: str) -> access_list.AccessList:
        return access_list.AccessList(presenters=observed.presenter_set_id(people))

    async def scenario() -> None:
        await add_namespace(get_client(), org, ns, classification="standard")
        await source_store.insert_source(src)
        await presenters.write(
            [
                presenters.presenter_row(
                    org,
                    ns,
                    src.source_id,
                    person,
                    connection_id=f"conn-{person[0]}",
                    consented_at=datetime.now(UTC),
                    notice_version=observed.NOTICE_VERSION,
                    version=1,
                    single_presenter_opt_in=True,
                )
                for person in (ADA, BOB)
            ]
        )

        first = await turn(40)
        mirror = first.mirror
        assert first.full and first.complete and first.reasons == {"too_large": 1}
        assert await copies(mirror) == {1: set_of(ADA), 2: set_of(ADA, BOB), 4: set_of(BOB)}
        ids = [observed.presenter_set_id(m) for m in ([ADA], [ADA, BOB], [BOB])]
        assert await presenters.known_sets(org, mirror, ids) == set(ids)
        assert sorted(kind.fetched) == [1, 2, 3, 4]

        standing[BOB] = False
        kind.opens[ADA] = [1, 2, 3, 5]
        second = await turn(0)
        assert not second.complete
        assert await copies(mirror) == {1: set_of(ADA), 2: set_of(ADA), 4: access_list.UNREAD}

        third = await turn(40)
        assert third.complete and third.reasons == {"too_large": 1}
        assert await copies(mirror) == {1: set_of(ADA), 2: set_of(ADA), 5: set_of(ADA)}
        assert sorted(kind.fetched) == [1, 2, 3, 4, 5]
        assert not (second.full or third.full)  # the full interval has not passed
        with sequential_reads():
            state = json.loads((await source_sync.mirror_state(src, mirror))["detail"])
        assert state["file_waits"][notion_paths.page_id_of(_page(3))][2] == "too_large"

        standing[ADA] = False
        fourth = await turn(40)
        assert fourth.complete and await copies(mirror) == {}
        with sequential_reads():
            state = json.loads((await source_sync.mirror_state(src, mirror))["detail"])
        assert (state["file_waits"], state["too_large"]) == ({}, 0)

    run(scenario)
