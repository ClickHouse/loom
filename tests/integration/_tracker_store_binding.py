"""One tracker binding over an external database and over Loom's store, both holding one
record, on the test's own ClickHouse. `tracker_store_binding` registers it on the external
database; `switch` moves it to either store.

The record: issues 1, 2 and 4 and change requests 3 and 5, each with a component, the
changes with their reviewers, and issues 1, 2 and 4 in releases. Change 3 fixes issue 1,
issue 2 duplicates issue 1, and change 5 fixes issue 4, linked while issue 4 was
`acme/gears#7`, before it moved.

- Loom's store holds each item as a document of the binding's read namespace with its
  facets, which the spec `to_loom` maps; the links as strong links, change 5's naming
  issue 4's old address; the move as a `moved` address alias; and release membership as
  a code host's boards hold it, a board for each release, with each issue's `member_of`
  link to it carrying the issue's status and fix version, written as a board listing
  writes them (`item_links_write.assert_batch`).
- The external database holds the contract's rows and `release_items`, each item's
  `upstream_id` its host document id as the tracker feed writes it. Change 5's edge
  names issue 4's old `source_id`, and no `item_aliases` row records the move. It also
  holds issue 999, which Loom's store does not.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import instances
from tests.integration._resources import ch_target, unique_org
from tests.integration._tracker_contract_db import _TYPES, _create

REPO = "acme/widgets"
MOVED_FROM = "acme/gears"


@dataclass(frozen=True)
class Item:
    number: int
    family: str  # issue or change
    title: str
    author: str
    state: str  # open, closed or merged

    @property
    def host_id(self) -> str:
        return f"{'PR' if self.family == 'change' else 'I'}_kwDOA{self.number}"

    @property
    def path(self) -> str:
        return "pull" if self.family == "change" else "issues"

    def address(self, repo: str = REPO, number: int | None = None) -> str:
        return f"github://{repo}/{self.path}/{number or self.number}"

    @property
    def url(self) -> str:
        return f"https://example.com/{REPO}/{self.path}/{self.number}"


ITEMS = (
    Item(1, "issue", "Spindle jams on start", "ann", "open"),
    Item(2, "issue", "Gauge reads twice", "bo", "closed"),
    Item(3, "change", "Free the spindle", "ann", "merged"),
    Item(4, "issue", "Belt slips under load", "bo", "open"),
    Item(5, "change", "Tighten the belt", "cy", "merged"),
)
NUMBERS = [i.number for i in ITEMS]
# (relation, from, to): change 3 fixes issue 1, change 5 fixes issue 4, and issue 2
# duplicates issue 1
LINKS = (("fixes", 3, 1), ("fixes", 5, 4), ("duplicate_of", 2, 1))
MOVED = {4: 7}  # issue 4 was acme/gears#7 when change 5 was linked to it
# issue -> (its status in a release, the releases it is in)
RELEASES = {1: ("Blockers", ("26.3",)), 2: ("Fixed", ("26.4",)), 4: ("Blockers", ("26.3", "26.4"))}
# release -> the number of its board, of the repository's owner
BOARDS = {"26.3": 7, "26.4": 8}
FIX_FIELD = "F_fix"  # the id of the boards' fix version field
COMPONENTS = {1: "ComponentA", 2: "ComponentB", 3: "ComponentA", 4: "ComponentA", 5: "ComponentA"}
REVIEWERS = {3: ("bo",), 5: ("ann", "bo")}
ONLY_EXTERNAL = Item(999, "issue", "Only in the team's database", "cy", "open")
_BY_NUMBER = {i.number: i for i in ITEMS}


@dataclass
class Binding:
    org: str
    name: str
    tracker_namespaces: tuple[str, str]
    read_ns: str
    database: str

    @property
    def tracker_ns(self) -> str:
        return self.tracker_namespaces[0]


def _external_rows(ch_client: Any, database: str, now: datetime) -> None:
    """The record as the tracker feed writes it: each id over the host document id."""
    from server.tracker.domain.columns import COLUMNS_READ
    from server.tracker.domain.item_ids import LEGACY_KIND, item_id

    columns = ["id", "source_id", "upstream_id", "number", "url", "title", "author"]
    columns += ["created_at", "updated_at", "closed_at", "primary_component"]

    def row(i: Item) -> list[Any]:
        closed = now if i.state != "open" else datetime(1970, 1, 1, tzinfo=UTC)
        return [
            item_id(i.family, i.host_id),
            f"{REPO}#{i.number}",
            i.host_id,
            i.number,
            i.url,
            i.title,
            i.author,
            now,
            now,
            closed,
            COMPONENTS.get(i.number, ""),
        ]

    issues = [i for i in (*ITEMS, ONLY_EXTERNAL) if i.family == "issue"]
    ch_client.insert(f"{database}.github_issues", [row(i) for i in issues], column_names=columns)
    ch_client.insert(
        f"{database}.github_prs",
        [
            [*row(i), i.number, i.state, int(i.state == "merged"), now, REVIEWERS[i.number]]
            for i in ITEMS
            if i.family == "change"
        ],
        column_names=[*columns, "pr_number", "state", "is_merged", "merged_at", "reviewers"],
    )

    release_columns = COLUMNS_READ["release_items"]
    ddl = ", ".join(f"`{c}` {_TYPES[t]}" for c, t in release_columns.items())
    ch_client.command(
        f"CREATE TABLE {database}.release_items ({ddl}) ENGINE = ReplacingMergeTree"
        " ORDER BY (release_version, issue_number)"
    )
    ch_client.insert(
        f"{database}.release_items",
        [
            [version, n, REPO, status, _BY_NUMBER[n].state.upper(), _fix_version(version)]
            for n, (status, versions) in RELEASES.items()
            for version in versions
        ],
        column_names=[
            "release_version",
            "issue_number",
            "issue_repo",
            "status",
            "issue_state",
            "fix_version",
        ],
    )

    def end(number: int) -> tuple[str, Any]:
        """An edge end's type and id: a moved item's under its old `source_id`."""
        i, moved = _BY_NUMBER[number], MOVED.get(number)
        return LEGACY_KIND[i.family], item_id(
            i.family, f"{MOVED_FROM}#{moved}" if moved else i.host_id
        )

    edges = [(relation, end(a), end(z)) for relation, a, z in LINKS]
    ch_client.insert(
        f"{database}.edges",
        [[relation, kf, kt, idf, idt, now] for relation, (kf, idf), (kt, idt) in edges],
        column_names=["rel_type", "from_type", "to_type", "from_id", "to_id", "created_at"],
    )


def _fix_version(version: str) -> str:
    """The fix version of a release's issues, a field of its board."""
    return f"{version}.1"


def _board(version: str) -> str:
    """The address of a release's board."""
    from server.knowledge.domain.kinds.github_boards import BoardId, board_address

    return board_address(BoardId(REPO.split("/")[0], BOARDS[version]))


async def _board_links(org: str, ns: str) -> None:
    """Each release issue's `member_of` link to its release's board, carrying its status
    and fix version, written as a board listing writes them: under each board's asserter,
    owned by the issue."""
    from server.knowledge.app import github_boards, item_links_write
    from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion
    from server.knowledge.domain.kinds import github_boards as boards

    for version, number in BOARDS.items():
        asserter = boards.asserter("widgets", boards.BoardId(REPO.split("/")[0], number))
        owned = [
            item_links_write.Asserted(
                ItemRef(org, ns, _BY_NUMBER[n].address(), 1, "widgets"),
                [
                    LinkAssertion(
                        boards.RELATION,
                        _BY_NUMBER[n].address(),
                        _board(version),
                        Basis.DECLARED,
                        Authority.STRONG,
                        asserter,
                        {
                            boards.STATUS_ATTRIBUTE: status,
                            f"{boards.FIELD_ATTRIBUTE}{FIX_FIELD}": _fix_version(version),
                        },
                        authority_rule=boards.AUTHORITY_RULE,
                    )
                ],
            )
            for n, (status, versions) in RELEASES.items()
            if version in versions
        ]
        counts = await item_links_write.assert_batch(
            owned, writer=github_boards.BOARD_WRITER, asserters=asserter
        )
        assert counts.written == len(owned), counts


def _loom_rows(ch_client: Any, org: str, ns: str, now: datetime) -> None:
    """The same record as Loom holds it: documents of the code host's kind with their
    host ids, the facets the binding's spec maps, the strong links and the move; the
    board links are `_board_links`'."""
    from server.knowledge.domain.item_links import AliasReason, Authority, Basis, ItemRef
    from server.knowledge.domain.item_links import LinkAssertion as Assertion
    from server.knowledge.store.item_links import alias_row, link_row
    from tests.unit.item_link_rows import facet, insert_sql, writer

    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    documents = [
        {
            "org": org,
            "namespace": ns,
            "source_uri": i.address(),
            "title": i.title,
            "content": i.title,
            "metadata": json.dumps(
                {
                    "source_document_id": i.host_id,
                    "source_created_at": stamp,
                    "source_author": i.author,
                    "source_link": i.url,
                }
            ),
            "version": 1,
            "ingested_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for i in ITEMS
    ]
    times = {"closed": ("closed_at",), "merged": ("closed_at", "merged_at")}
    held = [
        (i.address(), fld, value)
        for i in ITEMS
        for fld, value in (("state", i.state), *((t, stamp) for t in times.get(i.state, ())))
    ]
    held += [(_BY_NUMBER[n].address(), "component", c) for n, c in COMPONENTS.items()]
    held += [(_BY_NUMBER[n].address(), "reviewer", r) for n, rs in REVIEWERS.items() for r in rs]
    facets = [{**facet(uri, fld, value, ns=ns), "org": org} for uri, fld, value in held]
    links = []
    for relation, a, z in LINKS:
        owner, far, moved = _BY_NUMBER[a].address(), _BY_NUMBER[z], MOVED.get(z)
        to = far.address(MOVED_FROM, moved) if moved else far.address()
        assertion = Assertion(
            relation, owner, to, Basis.DECLARED, Authority.STRONG, "declared:host"
        )
        ref = ItemRef(org, ns, owner, 1)
        links.append(link_row(ref, assertion, writer("ann"), asserted_at=now, version=1))
    aliases = [
        alias_row(
            ItemRef(org, ns, _BY_NUMBER[n].address(), 1),
            writer("ann"),
            alias_address=_BY_NUMBER[n].address(MOVED_FROM, earlier),
            canonical_address=_BY_NUMBER[n].address(),
            reason=AliasReason.MOVED,
            asserted_at=now,
            version=1,
        )
        for n, earlier in MOVED.items()
    ]
    for table, rows in (
        ("loom.documents", documents),
        ("loom.document_facets", facets),
        ("loom.item_links", links),
        ("loom.address_aliases", aliases),
    ):
        ch_client.command(insert_sql(table, rows))


@pytest.fixture
async def tracker_store_binding(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Binding]:
    """A registered binding of two tracker namespaces on the external database, with
    auth off; every replica reads bindings on Loom's store."""
    from server.auth.context import current_auth, set_current_auth
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.app import item_links_write
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_add
    from server.tracker.store.source import contract_reports, qa_intel, reset_cache_for_tests

    ch = get_client()
    await ch.connect()
    set_query_tag("test.tracker_store_binding")
    suffix = uuid.uuid4().hex[:10]
    b = Binding(
        org=unique_org("tracker-store"),
        name=f"switching{suffix}",
        tracker_namespaces=(f"tracker-{suffix}", f"tracker-b-{suffix}"),
        read_ns=f"team-{suffix}",
        database=f"tracker_store_{suffix}",
    )
    user, password = b.database, secrets.token_hex(24)
    now = datetime.now(UTC).replace(microsecond=0)
    old_auth = current_auth()

    async def every_replica_current(client: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    async def opened() -> bool:
        return True

    ch_client.command(f"CREATE DATABASE {b.database}")
    try:
        _create(ch_client, b.database)
        _external_rows(ch_client, b.database, now)
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        ch_client.command(f"GRANT SELECT ON {b.database}.* TO {user}")
        _loom_rows(ch_client, b.org, b.read_ns, now)
        monkeypatch.setattr(instances, "fleet_state", every_replica_current)
        monkeypatch.setattr(item_links_write, "links_open", opened)
        await _board_links(b.org, b.read_ns)
        monkeypatch.setattr(settings, "auth_required", False)
        monkeypatch.setattr(settings, "tracker_live_serve", True)
        monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
        monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
        monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)
        set_current_auth(None)  # auth off: the dev posture
        reset_cache_for_tests()
        target = ch_target()
        await handle_tracker_source_add(
            TrackerSourceAddInput(
                org=b.org,
                name=b.name,
                host=target["host"],
                port=int(target["port"]),
                secure=bool(target["secure"]),
                database=b.database,
                user=user,
                password=password,
                namespaces=[
                    TrackerSourceNamespaceSpec(namespace=ns, repos=[REPO])
                    for ns in b.tracker_namespaces
                ],
            )
        )
        yield b
    finally:
        set_current_auth(old_auth)
        if not ch.connected:  # an app's shutdown in the test disconnected it
            await ch.connect()
        registered = registry_sources.find(b.org, b.name)
        if registered is not None:
            await registry_sources.deactivate_source(registered)
        for table in ("documents", "document_facets", "item_links", "address_aliases"):
            ch_client.command(
                f"DELETE FROM loom.{table} WHERE org = {{org:String}}", parameters={"org": b.org}
            )
        reset_cache_for_tests()
        contract_reports.reset_for_tests()
        await qa_intel.close()
        await ch.disconnect()
        ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {b.database}")


def to_loom(b: Binding) -> dict[str, Any]:
    """A switch's spec: the code host's defaults, the close time an issue's state is read
    from, the component and reviewer facets, and the release items derived from the
    issues' links to the release boards."""
    from server.tracker.domain.store_loom import GITHUB_COLUMNS

    release_items = {
        "family": "issue",
        "explode_links": "member_of",
        "targets": {_board(version): version for version in BOARDS},
        "columns": {
            "release_version": "target",
            "issue_number": "item:number",
            "issue_repo": "item:container",
            "status": "link:status",
            "issue_state": "facet:state|upper",
            "fix_version": f"link:field.{FIX_FIELD}",
        },
    }
    spec = {
        "read_namespaces": [b.read_ns],
        "columns": {
            **GITHUB_COLUMNS,
            "closed_at": "closed_at",
            "primary_component": "component",
            "reviewers": "reviewer",
        },
        "tables": {"release_items": release_items},
    }
    return {"store_spec": spec}


async def switch(b: Binding, store: str, **over: Any) -> Any:
    """`tracker.source.set_mapping` with `store`, as the caller set in this process."""
    from server.tracker.api.models import TrackerSourceSetMappingInput
    from server.tracker.app.sources import handle_tracker_source_set_mapping

    return await handle_tracker_source_set_mapping(
        TrackerSourceSetMappingInput(org=b.org, name=b.name, store=store, **over)
    )
