"""The table reader over a scripted ClickHouse: what a profile may serve, its session
rules, its statements, its listing, its fetch and its removal check, alone and through
the sync engine. No test sends a request."""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import hashlib
import ipaddress
import json
import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from loom_source_worker import service_backend
from loom_source_worker._mcp_transport import resolve_public_address
from loom_source_worker._syntax import put_link
from loom_source_worker.loom_client import DOCUMENT_TURNS, HttpLoom, LoomOps
from loom_source_worker.readers import table as table_reader
from loom_source_worker.readers.table import TableSource, kept_tags
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import COMMIT_RESERVE_S, PUT_BATCH, SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import (
    ORIGINAL_MIN_BYTES_PER_S,
    ORIGINAL_RESERVE_S,
    ConfirmsAbsence,
    Page,
    ReaderError,
    SourceReader,
)
from object_fakes import KEY_ID, SECRET, Bucket, credential, objects_block
from table_fakes import (
    BINDING,
    ORIGIN,
    PIN,
    READ_GRANT,
    START_MS,
    SYSTEM,
    Row,
    Table,
    described,
    document,
    object_document,
    object_profile,
    profile,
    secret,
)
from turn_fakes import Loom, over_http

_LIMITS = {
    "max_execution_time": "30",
    "timeout_overflow_mode": "throw",
    "max_result_bytes": str(64 * 1024 * 1024),
    "result_overflow_mode": "throw",
}


@pytest.fixture
def password(tmp_path: Path) -> Path:
    return secret(tmp_path / "password", "first-password")


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


async def _pages(
    reader: SourceReader, checkpoint: str | None = None, *, full: bool = True
) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=full, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for listed in pages for item in listed.items]


def _rows(count: int, *, apart_ms: int = 1000, **keys: Any) -> list[Row]:
    """`count` rows `apart_ms` apart from START_MS, `row-1` first."""
    return [
        Row(f"row-{n}", START_MS + n * apart_ms, body=f"The whole text of row {n}.", **keys)
        for n in range(1, count + 1)
    ]


def _cursors(table: Table, kind: str) -> list[tuple[str, str]]:
    """The cursor each statement of `kind` was sent: its time and its id."""
    return [(values["at"], values["id"]) for values in table.of(kind)]


# The cursor of a walk's first statement: the last millisecond a `DateTime64(3)` holds.
_TOP = ("10413791999.999", "")
# A checkpoint with no walk open whose listing by change starts at the table's start.
_CHANGES_FROM_START = '{"v":2,"up":[0,""],"down":null,"walked":false}'


async def _refused(call: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await call
    return refused.value.code


class _Held(Loom):
    """`Loom` that keeps what a turn sent it: each copy's revision, the checkpoint and
    the copies a commit retired. `full` is what the next claim asks."""

    def __init__(self, item: str = "*") -> None:
        super().__init__(reader="table", due=10**6)
        self.item, self.full = item, True
        # The claim's `item_floor`; '' names none.
        self.item_floor = ""
        self.copies: dict[str, str] = {}
        self.checkpoint = ""
        self.retired: list[str] = []
        # What a put answers in place of the scripted answer, by document id: one that
        # names no upload, and one that names an upload.
        self.probe_answers: dict[str, str] = {}
        self.upload_answers: dict[str, str] = {}

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        answer = await super().claim(readers, digests, kinds)
        answer["source"].update(
            checkpoint=self.checkpoint,
            full=self.full,
            changed_since=True,
            items=[{"id": self.item}],
        )
        if self.item_floor:
            answer["source"]["item_floor"] = self.item_floor
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        items = [
            {"document_id": held, "revision": revision, "searchable": True}
            for held, revision in sorted(self.copies.items())
        ]
        return {"items": items, "next": ""}

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        answer = await super().put(arguments, timeout_s=timeout_s)
        answers = self.upload_answers if "upload_id" in arguments else self.probe_answers
        if arguments["document_id"] in answers:
            return {"status": answers[arguments["document_id"]]}
        if answer["status"] == "stored":
            self.copies[arguments["document_id"]] = arguments["revision"]
        return answer

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("commit", arguments)
        self.checkpoint = arguments["checkpoint"]
        gone = [seen["document_id"] for seen in arguments["observations"]]
        self.retired += [held for held in gone if self.copies.pop(held, None) is not None]
        return {"status": "ok", "next_due_s": 900, "source_id": "source-1", "retired": len(gone)}


async def _turn(
    loom: _Held,
    table: Table,
    held: Profile,
    *,
    http: bool = False,
    store: Bucket | None = None,
    **limits: int,
) -> TurnReport:
    """One turn of the engine over the reader class the backend builds for `held`. With
    `http`, its ops reach `loom` through the worker's HTTP client, which writes each as
    the JSON it sends the server. `store` holds a manifest's objects."""
    objects: dict[str, Any] = {}
    if store is not None:
        objects = {"object_transport": store, "object_resolve": store.resolve}
    backend = ServiceBackend([held], {"table": partial(table.source, **objects)})
    loom.digest = held.digest
    ops: LoomOps = loom
    if http:
        ops = HttpLoom(
            origin="https://loom.example",
            org=loom.org,
            token=lambda: "token",
            transport=over_http(loom),
        )
    try:
        return await run_turn(
            ops,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(**limits),
            now=asyncio.get_running_loop().time,
        )
    finally:
        if isinstance(ops, HttpLoom):
            await ops.aclose()


async def test_a_binding_outside_the_profiles_namespaces_or_items_is_refused_before_any_request(
    password: Path,
) -> None:
    """Fails when an approved profile serves a namespace it does not name, a container
    it does not name, a container when it has no container column or a list of
    selected documents, or when any request is sent before the refusal."""
    table = Table(_rows(2, container="acme/widgets"))
    whole = table.source(profile(password))
    split = table.source(profile(password, "container", items=["acme/widgets"]))

    def bound(**keys: Any) -> Any:
        return dataclasses.replace(BINDING, **keys)

    refused = [
        (whole, bound(namespace="other")),
        (whole, bound(items=("acme/widgets",))),
        (whole, bound(items=("*", "*"))),
        (whole, bound(selection="selected", items=("row-1",))),
        (split, bound(items=("acme/gadgets",))),
        (split, bound(items=("*",))),
        (split, bound(items=("acme/widgets",), namespace="other")),
    ]
    for source, binding in refused:
        with pytest.raises(ReaderError) as error:
            source.reader(binding)
        assert error.value.code == "tool_not_allowed"
    # The engine ends such a turn on that code, with nothing listed.
    loom = _Held("acme/gadgets")
    report = await _turn(loom, table, profile(password, "container", items=["acme/widgets"]))
    assert (report.error, report.counts["listed"]) == ("tool_not_allowed", 0)
    assert table.requests == [] and table.resolved == []

    assert _ids(await _pages(whole.reader(BINDING))) == ["row-2", "row-1"]
    assert _ids(await _pages(split.reader(bound(items=("acme/widgets",))))) == ["row-2", "row-1"]

    # A profile says which namespaces it serves, and names its items exactly when it
    # maps a container column.
    for wrong in (
        document(password, namespaces=[]),
        {key: value for key, value in document(password).items() if key != "namespaces"},
        document(password, "container"),
        document(password, items=["acme/widgets"]),
    ):
        with pytest.raises(ValueError):
            TableSource(parse_profile(json.dumps(wrong).encode()))


@pytest.mark.parametrize("readonly", ["0", "1", ""])
async def test_a_session_that_is_not_readonly_2_is_refused(password: Path, readonly: str) -> None:
    """Fails when a turn lists or reads through a session whose user can write or
    cannot set a statement's limits, when the statement that reads the setting
    carries a limit, which a session at 1 refuses before it answers, when a statement
    after it is sent without its time limit and result bounds, or when the setting is
    read more than once a turn."""
    table = Table(_rows(3))
    table.readonly = readonly
    reader = table.reader(profile(password))
    assert await _refused(_pages(reader)) == "tool_not_allowed"
    assert await _refused(reader.fetch("row-1", deadline=_soon())) == "tool_not_allowed"
    assert await reader.removed("row-1", deadline=_soon()) == "unknown"
    assert set(table.kinds()) == {"readonly"}

    table = Table(_rows(3, apart_ms=100_000))
    reader = table.reader(profile(password, page_rows=2))
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    assert table.kinds(kit=True) == [
        "readonly",
        *("grants", "grants_final", "roles", "columns", "clock", "unique"),
        *("walk", "walk", "listing", "count", "body"),
    ]
    asked, *bounded = table.requests
    assert not {*_LIMITS, "max_result_rows"} & set(asked.url.params)
    most_rows = ("1000", "1000", "1000", "10000", "1", "1", "2", "2", "2", "1", "1")
    for request, most in zip(bounded, most_rows, strict=True):
        settings = {name: request.url.params[name] for name in _LIMITS}
        assert (settings, request.url.params["max_result_rows"]) == (_LIMITS, most)


async def test_a_turn_reports_its_contract_and_ends_on_the_check_that_fails(
    password: Path,
) -> None:
    """Fails when a turn's commit leaves out the contract its profile declares, what it
    does with the table's access columns or what the turn's checks found, when a turn
    reads past a failed check, or when a failure does not end the turn with the check's
    code and name the check."""
    table, loom = Table(_rows(2)), _Held()
    report = await _turn(loom, table, profile(password), http=True)
    assert (report.error, report.counts["uploaded"]) == ("", 2)
    contract = {
        "contract": 1,
        "kind": "table",
        "access": "namespace",
        "deletion_mode": "snapshot",
        "permission_lag_s": None,
        "acl_columns": "use",
        "kit": {"passed": True, "check": "", "detail": ""},
    }
    *earlier, last = loom.sent("commit")
    assert earlier
    assert last["table_contract"] == contract
    assert all(commit["table_contract"] == contract for commit in earlier)

    written = "GRANT INSERT ON feed.documents TO reader"
    for change, code, check, detail in (
        (
            {"grants": [READ_GRANT, written], "grants_final": [READ_GRANT, written]},
            "tool_not_allowed",
            "grants",
            "the user holds INSERT ON feed.documents; a table source reads with SELECT only",
        ),
        ({"described": {"item_id": "String"}}, "mapping_changed", "columns", "title (title) is"),
        ({"described": {}}, "mapping_changed", "columns", "none of the 5 mapped columns is"),
        # A table that shows only unmapped columns is readable: the first mapped column
        # it lacks is named, not a table the user cannot see.
        (
            {"described": {"notes": "String"}},
            "mapping_changed",
            "columns",
            "id (item_id) is missing or not granted to the user",
        ),
        ({"now_ms": START_MS - 600_000}, "protocol", "clock", "the newest updated_at"),
    ):
        table, loom = Table(_rows(2)), _Held()
        for name, value in change.items():
            setattr(table, name, value)
        report = await _turn(loom, table, profile(password))
        assert (report.error, report.counts["listed"], loom.sent("put")) == (code, 0, [])
        kit = loom.sent("commit")[-1]["table_contract"]["kit"]
        assert (kit["passed"], kit["check"]) == (False, check)
        assert kit["detail"].startswith(detail)
        assert not {"walk", "listing"} & set(table.kinds())


def test_a_rows_links_and_facets_are_read_as_a_put_carries_them() -> None:
    """Fails when a link object or a facet value a put can carry is left out, when one
    it cannot is sent, when what was left out is not counted, or when a field with no
    value to send is sent or spends one of the fields a put carries."""
    link = {"relation": "cites", "target": "https://acme.example.com/a"}
    assert table_reader.entry_links(json.dumps([link, 7, "x", link])) == ((link, link), 2)
    many = json.dumps([link] * (table_reader.PUT_LINKS_MAX + 3))
    assert table_reader.entry_links(many) == ((link,) * table_reader.PUT_LINKS_MAX, 3)
    for none in (None, ""):
        assert table_reader.entry_links(none) == ((), 0)
    long = json.dumps([{"target": "x" * table_reader.LINKS_TEXT_BYTES}])
    for unread in ("not json", '{"a": 1}', long, 7, "[" * 10_000):
        assert table_reader.entry_links(unread) == ((), 1)

    assert table_reader.entry_facets(None) == ({}, 0)
    assert table_reader.entry_facets(["team"]) == ({}, 1)
    found = {"team": ["core", 3], "region": ["emea"], "bad": "x", "none": []}
    assert table_reader.entry_facets(found) == ({"team": ("core",), "region": ("emea",)}, 2)
    wide = {f"f{n}": ["a", "b"] for n in range(table_reader.PUT_FACETS_MAX + 1)}
    kept, invalid = table_reader.entry_facets({"empty": [], "unsent": [3], **wide})
    assert (len(kept), invalid) == (table_reader.PUT_FACETS_MAX, 3)
    assert "f0" in kept and "empty" not in kept
    most = table_reader.PUT_FACET_VALUES_MAX
    values = [f"v{n}" for n in range(most + 3)]
    assert table_reader.entry_facets({"team": ["v0", *values]}) == (
        {"team": tuple(values[:most])},
        3,
    )
    long = "x" * (table_reader.PUT_FACET_VALUE_CHARS_MAX + 1)
    named = "n" * (table_reader.PUT_FACET_NAME_CHARS_MAX + 1)
    assert table_reader.entry_facets({"team": ["core", long], named: ["a", "b"]}) == (
        {"team": ("core",)},
        3,
    )


async def test_what_a_put_cannot_send_costs_a_count_and_never_the_turn(password: Path) -> None:
    """Fails when a link holding NaN, an infinity or an escaped half of a surrogate pair,
    a `links` text or a facet name or value UTF-8 cannot write, or a column type UTF-8
    cannot write, reaches a put or a commit, whose JSON cannot hold it, or when what was
    left out is not counted."""
    link = {"relation": "cites", "target": "https://acme.example.com/a", "attributes": {}}
    unsendable = (
        '{"relation": "cites", "target": "a", "w": NaN}',
        '{"relation": "cites", "target": "a", "w": -Infinity}',
        '{"relation": "cites", "target": "a", "w": 1e999}',
        r'{"relation": "cites", "target": "\ud800"}',
    )
    rows = _rows(2)
    rows[0].links = f"[{json.dumps(link)}, {', '.join(unsendable)}]"
    rows[0].facets = {"team": ["core", "\ud800"], "\udc00": ["x"]}
    rows[1].links = "[\ud800]"
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "links", "facets"), http=True)
    assert (report.error, report.counts["uploaded"]) == ("", 2)
    sent = {put["document_id"]: put for put in loom.sent("put")}
    assert (sent["row-1"]["links"], sent["row-1"]["facets"]) == ([link], {"team": ["core"]})
    assert "links" not in sent["row-2"]
    assert (report.counts["links_invalid"], report.counts["facets_invalid"]) == (5, 2)

    # A failed check's text holds the type the origin answered, escaped.
    table, loom = Table(_rows(1)), _Held()
    table.described = {"item_id": "String", "title": "Enum8('\x1b\ud800' = 1)"}
    report = await _turn(loom, table, profile(password), http=True)
    assert report.error == "mapping_changed"
    kit = loom.sent("commit")[-1]["table_contract"]["kit"]
    assert kit["detail"].startswith("title (title) is Enum8('\\x1b\\ud800' = 1); admitted:")


@pytest.mark.parametrize("batched", [False, True], ids=["put", "put_batch"])
async def test_a_turn_sends_each_rows_links_and_facets_and_counts_what_it_left_out(
    password: Path, batched: bool
) -> None:
    """Fails when an upload, by put or in a batch, leaves out a row's links or facets,
    carries them for a row that has none, or when the entries the worker or the server
    left out, or the copy's derive did not store, are not counted."""
    link = {"relation": "cites", "target": "https://acme.example.com/a", "attributes": {}}
    rows = _rows(3)
    rows[0].links, rows[0].facets = json.dumps([link, 7]), {"team": ["core", 3]}
    rows[1].links = "not json"
    # What the server answers for a row with links: one it did not keep, and what the
    # copy's derive did not store; a count that does not read is not added.
    refused = {
        "links_invalid": 1,
        "links_refused": {"relation_unknown": 2, "self_link": "1"},
        "links_capped": 1,
        "facets_dropped": 2,
    }

    class _Refusing(_Held):
        async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
            answer = await super().put(arguments)
            return {**answer, **refused} if arguments.get("links") else answer

        async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
            answer = await super().put_batch(arguments, key=key)
            results = [
                {**result, **refused} if entry.get("links") else result
                for entry, result in zip(arguments["entries"], answer["results"], strict=True)
            ]
            return {"results": results}

    table, loom = Table(rows), _Refusing()
    loom.features = [PUT_BATCH] if batched else None
    report = await _turn(loom, table, profile(password, "links", "facets"), http=True)
    assert report.error == ""
    uploads = [
        *loom.sent("put"),
        *(entry for call in loom.sent("put_batch") for entry in call["entries"]),
    ]
    assert len(loom.sent("put_batch" if batched else "put")) >= 1
    sent = {one["document_id"]: one for one in uploads}
    assert (sent["row-1"]["links"], sent["row-1"]["facets"]) == ([link], {"team": ["core"]})
    assert not {"links", "facets"} & ({*sent["row-2"]} | {*sent["row-3"]})
    # 1 the worker could not read on each of two rows, and 1 the server refused.
    assert (report.counts["links_invalid"], report.counts["facets_invalid"]) == (3, 1)
    counted = loom.sent("commit")[-1]["counts"]
    assert (counted["links_invalid"], counted["links_capped"], counted["facets_dropped"]) == (
        3,
        1,
        2,
    )
    assert counted["links_refused"] == report.counts["links_refused"] == {"relation_unknown": 2}


@pytest.mark.parametrize(
    "name",
    ["docs; DROP TABLE x", "a-b", "1abc", "a.b", "a`b", "", "name\n", "tïtle", "a b", "x" * 129],
)
def test_identifiers_outside_the_pattern_are_refused_at_load(password: Path, name: str) -> None:
    """Fails when a database, table or column name that is not a plain identifier
    reaches a statement, or when a worker starts with such a profile."""
    plain = document(password, "date", "revision", "tags", "deleted", "private", "fresh_until")
    for key in ("database", "table"):
        with pytest.raises(ValueError):
            TableSource(parse_profile(json.dumps({**plain, key: name}).encode()))
    for column in plain["columns"]:
        wrong = {**plain, "columns": {**plain["columns"], column: name}}
        held = parse_profile(json.dumps(wrong).encode())
        with pytest.raises(ValueError):
            TableSource(held)
        with pytest.raises(ValueError):
            ServiceBackend([held])
    # A key the profile does not have is refused too: no free text reaches a statement.
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**plain, "where": "1 = 1"}).encode()))
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**plain, "page_rows": 10_001}).encode()))


async def test_values_are_parameters_never_spliced(password: Path) -> None:
    """Fails when an id or an item reaches the text of a statement, when a statement's
    text differs between two calls, or when a value with a quote, a backslash or a
    tab does not come back as the row it names."""
    hostile = "it's \\ a\tid' OR 1 = 1 --"
    item = "acme/widgets' OR ''='"
    table = Table(
        [
            Row(hostile, START_MS, body="The hostile row.", container=item),
            Row("plain", START_MS + 1, body="The plain row.", container=item),
            Row(hostile, START_MS, body="Another container's row.", container="other"),
        ]
    )
    held = profile(
        password,
        "container",
        "deleted",
        "private",
        items=[item],
        page_rows=1,
        deletion_mode="column",
    )
    binding = dataclasses.replace(BINDING, items=(item,))
    # The walk alone, then the listing by change alone.
    assert _ids(await _pages(table.reader(held, binding, pages_per_call=3))) == ["plain", hostile]
    reader = table.reader(held, binding)
    assert _ids(await _pages(reader, _CHANGES_FROM_START, full=False)) == [hostile, "plain"]
    assert (await reader.fetch(hostile, deadline=_soon())).text == "The hostile row."
    assert await reader.removed(hostile, deadline=_soon()) == "present"
    # The engine asks the table about the copies a complete listing did not name.
    assert isinstance(reader, ConfirmsAbsence)
    assert await reader.still_held([hostile, "other's"], deadline=_soon()) == {hostile}

    by_kind: dict[str, set[str]] = {}
    for kind, statement, values in table.sent:
        assert hostile not in statement and item not in statement and " OR " not in statement
        if kind in SYSTEM:
            assert values in ({}, {"db": "feed", "t": "documents"})
            continue
        by_kind.setdefault(kind, set()).add(statement)
        if kind != "readonly":
            assert values["item"] == item
    # A column listing from the table's start reads the scope's count, its estimate, on
    # its own before its first page.
    assert table.kinds()[:2] == ["readonly", "count"]
    assert {kind: len(texts) for kind, texts in by_kind.items()} == dict.fromkeys(
        ("readonly", "clock", "unique", "count", "walk", "listing", "body", "marks", "held"), 1
    )
    (walk,), (listing,), (still,) = by_kind["walk"], by_kind["listing"], by_kind["held"]
    # Every column is written with its table, so a column the profile maps is never
    # read as one of the statement's own aliases.
    table_name = "`feed`.`documents`"
    statement = (
        "SELECT <t>.`item_id` AS id, "
        "toString(toUnixTimestamp64Milli(toDateTime64(<t>.`changed_at`, 3))) AS at, "
        "<t>.`deleted` != 0 AS deleted, <t>.`is_private` != 0 AS private "
        "FROM <t> "
        "WHERE (<t>.`changed_at`, <t>.`item_id`) <past> ({at:DateTime64(3)}, {id:String})<since> "
        "AND <t>.`repository` = {item:String} "
        "AND length(<t>.`item_id`) BETWEEN 1 AND {id_bytes:UInt32} "
        "ORDER BY <order> LIMIT {page_rows:UInt32} FORMAT JSON"
    ).replace("<t>", table_name)
    ascending = "<t>.`changed_at`, <t>.`item_id`".replace("<t>", table_name)
    descending = "<t>.`changed_at` DESC, <t>.`item_id` DESC".replace("<t>", table_name)
    since = " AND <t>.`changed_at` >= toDateTime64(0, 3)".replace("<t>", table_name)
    assert listing == statement.replace("<past>", ">").replace("<order>", ascending).replace(
        "<since>", ""
    )
    assert walk == statement.replace("<past>", "<").replace("<order>", descending).replace(
        "<since>", since
    )
    # The newest row of each asked id, with its marks.
    assert still == (
        "SELECT <t>.`item_id` AS id, <t>.`deleted` != 0 AS deleted, "
        "<t>.`is_private` != 0 AS private FROM <t> "
        "WHERE <t>.`item_id` IN ({id_0:String}, {id_1:String}) "
        "AND <t>.`repository` = {item:String} "
        "ORDER BY <t>.`changed_at` DESC LIMIT 1 BY <t>.`item_id` FORMAT JSON"
    ).replace("<t>", table_name)
    # A cursor is two parameters: a time that reads the same in every time zone, and the
    # id as ClickHouse reads an escaped value.
    assert _cursors(table, "walk") == [
        _TOP,
        (f"{START_MS // 1000}.001", "plain"),
        (f"{START_MS // 1000}.000", hostile),
    ]
    assert _cursors(table, "listing") == [
        ("0.000", ""),
        (f"{START_MS // 1000}.000", hostile),
        (f"{START_MS // 1000}.001", "plain"),
    ]
    sent = table.asked("listing")[1].url.params["param_id"]
    assert sent == "it's \\\\ a\\tid' OR 1 = 1 --"
    # `FINAL` is the profile's to ask.
    final = Table(_rows(1))
    await _pages(final.reader(profile(password, final=True)))
    assert "FROM `feed`.`documents` FINAL WHERE" in final.statements("listing")[0]


async def test_a_statement_about_unnamed_copies_names_as_many_as_its_url_holds(
    password: Path,
) -> None:
    """Fails when `held_batches` leaves out, repeats or reorders an id, puts more than
    500 ids in a statement, stops short of 500 short ids, or cuts a batch whose request
    the HTTP client refuses as too long under the longest item, so the absence check of
    a large deletion would end the turn or need more statements than the turn has."""
    item = "\U0001f600" * 2048
    held = profile(password, "container", items=[item])
    slashes = [f"{n:02d}".rjust(2048, "\\") for n in range(3)]
    short = [f"doc-{n:04d}" for n in range(1000)]
    plain = [f"plain-{n:02d}".ljust(2048, "x") for n in range(16)]
    ids = [*slashes, *short, *plain]
    table = Table([Row(one, START_MS, container=item) for one in ids[::2]])
    reader = table.reader(held, dataclasses.replace(BINDING, items=(item,)))
    assert isinstance(reader, ConfirmsAbsence)

    batches = list(reader.held_batches(ids))

    # Two ids of escaped backslashes fill a statement's URL, 500 short ids its count,
    # and 15 plain ids of 2,048 bytes its URL.
    assert [len(batch) for batch in batches] == [2, 500, 500, 16, 1]
    assert [one for batch in batches for one in batch] == ids
    found: set[str] = set()
    for batch in batches:
        found |= await reader.still_held(batch, deadline=_soon())
    assert found == set(ids[::2])
    assert max(len(request.url.query) for request in table.requests) <= 65_536


async def test_the_password_is_read_each_turn_and_sent_in_a_header_only(password: Path) -> None:
    """Fails when the password is kept from one turn to the next, appears in a URL or
    in a statement, or when a turn whose password file cannot be read sends a
    request."""
    table = Table(_rows(2))
    source = table.source(profile(password))
    reader = source.reader(BINDING)
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    secret(password, "second-password")
    await _pages(source.reader(BINDING))

    keys = [request.headers["x-clickhouse-key"] for request in table.requests]
    # Each turn's first listing runs the contract's six checks before it.
    assert keys == ["first-password"] * 11 + ["second-password"] * 10
    for request in table.requests:
        assert request.headers["x-clickhouse-user"] == "reader"
        assert "authorization" not in request.headers
        assert "password" not in str(request.url) and b"password" not in request.content

    # A file any user may read is no secret file, and neither is one that is gone.
    del table.requests[:]
    for spoil in (partial(Path.chmod, password, 0o644), partial(Path.unlink, password)):
        spoil()
        assert await _refused(_pages(source.reader(BINDING))) == "reconnect_required"
    assert table.requests == []


async def test_a_private_row_is_listed_as_gone_unless_the_profile_allows_it(
    password: Path,
) -> None:
    """Fails when a row marked private, or one whose mark is NULL, is listed, read or
    uploaded under a profile that does not allow private rows, when it is counted as
    a failure, or when a profile that allows them does not upload it."""
    rows = _rows(4)
    rows[1].private = 1
    rows[3].private = None
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "private"))
    assert (report.listing, report.error) == ("complete", "")
    assert (report.counts["listed"], report.counts["uploaded"], report.counts["failed"]) == (
        2,
        2,
        0,
    )
    assert sorted(loom.copies) == ["row-1", "row-3"]
    assert [values["id"] for values in table.of("body")] == ["row-3", "row-1"]
    walked, _ = await _pages(table.reader(profile(password, "private")))
    assert walked.gone == ["row-4", "row-2"]
    # A read by key refuses the row too: a private row is no document.
    reader = table.reader(profile(password, "private"))
    for hidden in ("row-2", "row-4"):
        assert await _refused(reader.fetch(hidden, deadline=_soon())) == "protocol"

    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "private", allow_private=True))
    assert (report.counts["listed"], report.counts["uploaded"]) == (4, 4)
    # A profile that maps no `private` column reads no mark, and lists every row.
    table = Table(rows)
    listed = _ids(await _pages(table.reader(profile(password))))
    assert listed == ["row-4", "row-3", "row-2", "row-1"]


async def _retired_after(password: Path, mark: str, mode: str) -> None:
    """Two turns over three rows of a `mode` table; between them `row-2` gets `mark` and
    a new time. Then a fresh reader's read by key and removal check of a row that gets
    the mark after its listing."""
    rows = _rows(3)
    held = profile(password, "deleted", "private", deletion_mode=mode)
    table, loom = Table(rows), _Held()
    await _turn(loom, table, held)
    assert sorted(loom.copies) == ["row-1", "row-2", "row-3"]

    setattr(rows[1], mark, 1)
    rows[1].at = START_MS + 10_000
    del table.sent[:]
    loom.full = False
    report = await _turn(loom, table, held)
    assert (loom.retired, report.retired) == (["row-2"], 1)
    # The copy went by its row's mark, not by its absence from a listing.
    seen = [seen for commit in loom.sent("commit") for seen in commit["observations"]]
    assert [(one["document_id"], one["kind"]) for one in seen] == [("row-2", "gone")]
    assert (report.counts["failed"], report.counts["uploaded"], report.error) == (0, 0, "")
    # The marked row was not read.
    assert table.of("body") == []

    # A row that gets its mark between the listing and the read is no document, and
    # the removal check reports it gone; a row the table no longer holds is not.
    reader = table.reader(held)
    rows[1].deleted = rows[1].private = 0
    await _pages(reader)
    setattr(rows[1], mark, 1)
    assert await _refused(reader.fetch("row-2", deadline=_soon())) == "protocol"
    assert await reader.removed("row-2", deadline=_soon()) == "gone"
    assert await reader.removed("row-1", deadline=_soon()) == "present"
    assert await _refused(reader.fetch("row-9", deadline=_soon())) == "protocol"
    assert await reader.removed("row-9", deadline=_soon()) == "unknown"
    # A reader that listed nothing has no evidence, and an outage is none.
    assert await table.reader(held).removed("row-2", deadline=_soon()) == "unknown"
    table.down = True
    assert await reader.removed("row-2", deadline=_soon()) == "unknown"


@pytest.mark.parametrize("mode", ["snapshot", "column"])
async def test_a_row_turned_private_retires_its_copy(password: Path, mode: str) -> None:
    """Fails when the copy of a row that was marked private stays, when the row is
    read again, when the turn counts it as a failure, or when a read by key or the
    removal check does not answer the row gone, under either deletion mode."""
    await _retired_after(password, "private", mode)


@pytest.mark.parametrize("mode", ["snapshot", "column"])
async def test_a_deleted_row_is_gone(password: Path, mode: str) -> None:
    """Fails when the copy of a row that was marked deleted stays, when the row is
    read, or when a row that is merely absent by key is reported gone, under either
    deletion mode."""
    await _retired_after(password, "deleted", mode)


async def test_the_body_read_repeats_the_container_predicate(password: Path) -> None:
    """Fails when a read by key answers a row of another container that has the same
    id, or when the listing, the read or the removal check leaves the container out
    of its statement."""
    table = Table(
        [
            Row("7", START_MS, body="The widgets issue.", container="acme/widgets"),
            Row("7", START_MS + 5, body="The gadgets issue.", container="acme/gadgets"),
            Row("8", START_MS + 6, body="Only in gadgets.", container="acme/gadgets"),
        ]
    )
    held = profile(password, "container", "deleted", items=["acme/widgets", "acme/gadgets"])
    reader = table.reader(held, dataclasses.replace(BINDING, items=("acme/widgets",)))
    assert _ids(await _pages(reader)) == ["7"]
    assert (await reader.fetch("7", deadline=_soon())).text == "The widgets issue."
    assert await _refused(reader.fetch("8", deadline=_soon())) == "protocol"
    assert await reader.removed("8", deadline=_soon()) == "unknown"
    for kind, statement, values in table.sent[1:]:
        if kind in SYSTEM:
            continue
        assert "`feed`.`documents`.`repository` = {item:String}" in statement, kind
        assert values["item"] == "acme/widgets"
    assert table.kinds() == ["readonly", "walk", "listing", "count", "body", "body", "marks"]


async def test_a_partition_column_names_each_listed_and_fetched_row_partition(
    password: Path,
) -> None:
    """Fails when a profile that maps `partition` does not list and fetch each row with
    its value, as text cut to the put's bound, or when a NULL is not read as none."""
    table = Table(
        [
            Row("1", START_MS, partition="eu-west"),
            Row("2", START_MS + 1, partition="r" * 200),
            Row("3", START_MS + 2, partition=None),
        ]
    )
    reader = table.reader(profile(password, "partition"))
    listed = {item.id: item.partition for page in await _pages(reader) for item in page.items}
    fetched = {key: (await reader.fetch(key, deadline=_soon())).partition for key in "123"}
    assert (
        listed == fetched == {"1": "eu-west", "2": "r" * table_reader.MAX_PARTITION_CHARS, "3": ""}
    )
    assert table.kinds() == ["readonly", "walk", "listing", "count", "body", "body", "body"]
    for kind, statement, _ in table.sent:
        if kind in ("walk", "listing", "body"):
            assert "toString(`feed`.`documents`.`region`) AS partition" in statement, kind
    unmapped = Table([Row("1", START_MS, partition="eu-west")])
    reader = unmapped.reader(profile(password))
    assert [item.partition for page in await _pages(reader) for item in page.items] == [""]
    assert all(" AS partition" not in statement for _, statement, _ in unmapped.sent)


async def test_a_stale_table_ends_the_turn_and_retires_nothing(
    password: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a turn lists a table whose newest `fresh_until` has passed, reports
    its listing complete, retires a copy, or leaves the watermark out of the log."""
    table, loom, held = Table(_rows(2)), _Held(), profile(password, "fresh_until")
    loom.copies = {"row-1": "r", "row-2": "r", "row-7": "r"}
    table.stale = True
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.readers.table"):
        report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("upstream_unavailable", "partial")
    assert (report.retired, loom.retired, len(loom.copies)) == (0, [], 3)
    assert table.kinds() == ["readonly", "stale"]
    assert "fresh_until=2026-01-04 23:00:00.000" in caplog.text and "team/wiki" in caplog.text
    (last,) = loom.sent("commit")
    assert (last["checkpoint"], last["observations"]) == ("", [])

    # A table whose feed runs lists whole, and the copy of the absent row goes.
    table.stale = False
    del table.sent[:]
    report = await _turn(loom, table, held)
    assert (report.error, report.listing, loom.retired) == ("", "complete", ["row-7"])
    assert table.kinds()[:3] == ["readonly", "stale", "walk"]
    assert table.statements("stale")[-1].endswith("FROM `feed`.`documents` FORMAT JSON")
    # A profile that maps no `fresh_until` asks no such statement.
    plain = Table(_rows(1))
    await _pages(plain.reader(profile(password)))
    assert plain.kinds() == ["readonly", "walk", "listing", "count"]


_WHOLE = b'{"meta":[],"data":[{"id":"row-1","at":"1767571201000"}],"rows":1}'
_EXCEPTION = (
    b'{"meta":[],"data":[{"id":"row-1","at":"1767571201000"}\n__exception__\nabcdefgh\n'
    b"Code: 159. DB::Exception: Timeout exceeded. (TIMEOUT_EXCEEDED)\n63 abcdefgh\n__exception__\n"
)


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(200, content=_WHOLE[:-12]), "upstream_unavailable"),
        (httpx.Response(200, content=_EXCEPTION), "upstream_unavailable"),
        (
            httpx.Response(200, json={"data": [], "rows": 0, "exception": "Code: 159."}),
            "upstream_unavailable",
        ),
        (
            httpx.Response(200, json={"data": [{"id": "a", "at": "1"}], "rows": 2}),
            "upstream_unavailable",
        ),
        (httpx.Response(200, json=[{"id": "a", "at": "1"}]), "upstream_unavailable"),
        (httpx.Response(200, content=b""), "upstream_unavailable"),
        (
            httpx.Response(500, text="Code: 396. DB::Exception: Limit for result exceeded"),
            "upstream_unavailable",
        ),
        (
            httpx.Response(403, text="Code: 516. DB::Exception: Authentication failed"),
            "upstream_unavailable",
        ),
        (httpx.Response(503), "upstream_unavailable"),
        (httpx.Response(302, headers={"location": ORIGIN + "/elsewhere"}), "upstream_unavailable"),
        (
            httpx.Response(
                200, content=gzip.compress(_WHOLE), headers={"content-encoding": "gzip"}
            ),
            "upstream_unavailable",
        ),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503, headers={"retry-after": "30"}), "rate_limited"),
    ],
)
async def test_a_cut_body_or_an_exception_in_the_body_is_upstream_unavailable(
    password: Path, answer: httpx.Response, code: str
) -> None:
    """Fails when an answer that was cut, that an exception ended, that names another
    count of rows than it holds or that is no success lists a row, when a redirect is
    followed, or when an origin that asks for a wait is not reported as one, a removal
    check's included."""
    table = Table(_rows(1))
    table.instead[("walk", 1)] = answer
    reader = table.reader(profile(password))
    with pytest.raises(ReaderError) as refused:
        await _pages(reader)
    assert refused.value.code == code
    assert table.kinds() == ["readonly", "walk"]

    # The same answer to a read by key fails the turn, not the one document.
    table = Table(_rows(1))
    table.instead[("body", 1)] = answer
    assert await _refused(table.reader(profile(password)).fetch("row-1", deadline=_soon())) == code

    # A removal check reads it as `unknown`, but for a wait, which ends the turn.
    table = Table(_rows(1))
    reader = table.reader(profile(password, "deleted"))
    await _pages(reader)
    table.instead[("marks", 1)] = answer
    checked = reader.removed("row-1", deadline=_soon())
    if code == "rate_limited":
        assert await _refused(checked) == code
    else:
        assert await checked == "unknown"


@pytest.mark.parametrize(
    "row",
    [
        b'{"id":"a","at":"soon"}',
        b'{"id":"a","at":null}',
        b'{"id":"a","at":"-1"}',
        b'{"id":"","at":"1"}',
        b'{"id":null,"at":"1"}',
        b'{"id":"\\ud800","at":"1"}',
    ],
)
async def test_a_listed_row_without_a_time_or_an_id_ends_the_turn(
    password: Path, row: bytes
) -> None:
    """Fails when a listing goes on past a row its cursor cannot name, so the rows
    after it are listed again without end, when half of a surrogate pair in an id
    raises anything but a reader's refusal, or when the same answer to a read by key
    costs more than the one document."""
    answer = httpx.Response(200, content=b'{"data":[' + row + b'],"rows":1}')
    for kind, checkpoint in (("walk", None), ("listing", _CHANGES_FROM_START)):
        table = Table(_rows(1))
        table.instead[(kind, 1)] = answer
        listing = _pages(table.reader(profile(password)), checkpoint, full=False)
        assert await _refused(listing) == "upstream_unavailable"

    table = Table(_rows(1))
    table.instead[("body", 1)] = answer
    assert await _refused(table.reader(profile(password)).fetch("row-1", deadline=_soon())) == (
        "protocol"
    )


async def test_an_origin_that_does_not_answer_is_upstream_unavailable(password: Path) -> None:
    """Fails when a connection failure ends a turn on another code, or when a turn
    whose deadline has passed sends a statement."""
    table = Table(_rows(1))
    table.down = True
    assert await _refused(_pages(table.reader(profile(password)))) == "upstream_unavailable"
    table = Table(_rows(1))
    reader = table.reader(profile(password))
    late = reader.fetch("row-1", deadline=asyncio.get_running_loop().time() - 1)
    assert await _refused(late) == "timeout"
    assert table.requests == []


async def test_the_listing_starts_60_seconds_before_the_checkpoint_and_skips_unchanged_rows(
    password: Path,
) -> None:
    """Fails when a listing by time starts at its checkpoint and so misses a row
    written just before it, starts at the table's start, reads a row whose revision
    its copy has, or moves the checkpoint back."""
    rows = [
        Row("old", START_MS, body="An old row."),
        Row("recent", START_MS + 100_000, body="A recent row."),
        Row("newest", START_MS + 120_000, body="The newest row."),
    ]
    table, loom, held = Table(rows), _Held(), profile(password)
    first = await _turn(loom, table, held)
    assert (first.listing, first.counts["uploaded"]) == ("complete", 3)
    # A copy's revision is the row's time when the profile maps no revision column.
    assert loom.copies["newest"] == str(START_MS + 120_000)
    closed = {"v": 2, "up": [START_MS + 120_000, ""], "down": None, "walked": False}
    assert json.loads(loom.checkpoint) == closed

    # A row is written 30 seconds before the newest one, after the listing passed.
    table.rows.append(Row("late", START_MS + 90_000, body="A row written out of order."))
    del table.sent[:]
    loom.full = False
    second = await _turn(loom, table, held)
    assert [(values["at"], values["id"]) for values in table.of("listing")] == [
        (f"{(START_MS + 60_000) // 1000}.000", "")
    ]
    assert (second.counts["listed"], second.counts["unchanged"], second.counts["uploaded"]) == (
        3,
        2,
        1,
    )
    assert [values["id"] for values in table.of("body")] == ["late"]
    assert json.loads(loom.checkpoint) == closed

    # A listing by time that names nothing keeps its checkpoint.
    del table.rows[:]
    third = await _turn(loom, table, held)
    assert (third.counts["listed"], third.retired) == (0, 0)
    assert json.loads(loom.checkpoint) == closed
    # A row's own revision column decides when the profile maps one, and an empty one
    # falls back to the row's time.
    table = Table([Row("a", START_MS, revision="sha-1"), Row("b", START_MS + 1)])
    walked, _ = await _pages(table.reader(profile(password, "revision")))
    assert [item.revision for item in walked.items] == [str(START_MS + 1), "sha-1"]


async def test_the_cursor_passes_rows_with_equal_update_times_once(password: Path) -> None:
    """Fails when rows that share one update time are listed twice or skipped at a
    page's edge, by the walk or by the listing by change, when the cursor is the time
    alone, when a page that does not move the cursor is asked for again without end, or
    when a row out of a leg's order is passed over as if it had been named and its copy
    is retired."""
    rows = [Row(f"row-{n}", START_MS, body=f"Row {n}.") for n in (3, 1, 5, 2, 4)]
    table = Table(rows)
    held = profile(password, page_rows=2)
    walked = await _pages(table.reader(held, pages_per_call=3))
    assert [[item.id for item in page.items] for page in walked] == [
        ["row-5", "row-4"],
        ["row-3", "row-2"],
        ["row-1"],
    ]
    stamp = f"{START_MS // 1000}.000"
    assert _cursors(table, "walk") == [_TOP, (stamp, "row-4"), (stamp, "row-2")]
    changed = await _pages(table.reader(held), _CHANGES_FROM_START, full=False)
    assert [[item.id for item in page.items] for page in changed] == [
        ["row-1", "row-2"],
        ["row-3", "row-4"],
        ["row-5"],
    ]
    assert _cursors(table, "listing") == [("0.000", ""), (stamp, "row-2"), (stamp, "row-4")]
    assert [(page.more, page.complete) for page in changed] == [
        (True, False),
        (True, False),
        (False, False),
    ]

    # A table that answers the same rows again, as one whose time column is finer than
    # a millisecond may, ends the turn; a row named twice in one page is listed once.
    for kind, checkpoint, first, second in (
        ("walk", None, "row-5", "row-4"),
        ("listing", _CHANGES_FROM_START, "row-1", "row-2"),
    ):
        again = [{"id": first, "at": str(START_MS)}] * 2
        table = Table(rows)
        for number in (2, 3):
            table.instead[(kind, number)] = httpx.Response(200, json={"data": again, "rows": 2})
        reader = table.reader(held)
        assert await _refused(_pages(reader, checkpoint, full=False)) == "protocol"
        table = Table(rows)
        table.instead[(kind, 1)] = httpx.Response(200, json={"data": again, "rows": 2})
        pages = await _pages(table.reader(held, pages_per_call=3), checkpoint, full=False)
        assert _ids(pages)[:2] == [first, second]
        # A page of the cursor's own row does not move the cursor.
        stalled = [{"id": second, "at": str(START_MS)}] * 2
        table = Table(rows)
        table.instead[(kind, 2)] = httpx.Response(200, json={"data": stalled, "rows": 2})
        assert await _refused(_pages(table.reader(held), checkpoint, full=False)) == "protocol"

    # A table whose order is not the leg's, as one whose time column is finer than a
    # millisecond: `a` was written after `b` within one millisecond. No listing names
    # `a`, so the turn ends at it and no copy is retired.
    for kind, unordered in (("walk", ["a", "b"]), ("listing", ["b", "a"])):
        answer = [{"id": key, "at": str(START_MS)} for key in unordered]
        table, loom = Table([Row("a", START_MS), Row("b", START_MS)]), _Held()
        loom.copies = {"a": "r", "b": "r"}
        loom.checkpoint, loom.full = ("", True) if kind == "walk" else (_CHANGES_FROM_START, False)
        table.instead[(kind, 1)] = httpx.Response(200, json={"data": answer, "rows": 2})
        report = await _turn(loom, table, profile(password))
        assert (report.error, report.listing) == ("protocol", "partial")
        assert (report.retired, loom.retired, sorted(loom.copies)) == (0, [], ["a", "b"])


async def test_an_oversized_or_reserved_tag_is_left_out(
    password: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an upload carries a tag the put refuses (over 64 characters, empty,
    or with a prefix the put sets itself in any case), more than 32 tags or a tag
    twice, when a tag inside the bounds is dropped, or when the log does not count
    what was left out."""
    tags = ["bug", "x" * 64, "x" * 65, "Source:other", "source-id:9", "source-kind:doc", "", "bug"]
    table, loom = Table([Row("a", START_MS, tags=[*tags, 7])]), _Held()
    with caplog.at_level(logging.INFO, logger="loom_source_worker.readers.table"):
        report = await _turn(loom, table, profile(password, "tags"))
    assert report.counts["uploaded"] == 1
    assert loom.sent("put")[0]["tags"] == ["bug", "x" * 64]
    assert "left out tags: source='team/wiki' tags=6" in caplog.text

    many = [f"label-{n}" for n in range(40)]
    assert kept_tags(many) == (tuple(many[:32]), 8)
    assert kept_tags(["state:open", "area/search"]) == (("state:open", "area/search"), 0)
    assert kept_tags(None) == ((), 0)
    # A profile that maps no tags column sends none, and says what the text is.
    table, loom = Table([Row("a", START_MS, tags=["bug"], link="https://example.com/a")]), _Held()
    await _turn(loom, table, profile(password, body_format="markdown"))
    (put,) = loom.sent("put")
    assert (put["tags"], put["mime_type"], put["title"]) == ([], "text/markdown", "a")
    assert (put["source_link"], put["modified_at"]) == (
        "https://example.com/a",
        "2026-01-05T00:00:00+00:00",
    )


async def test_a_row_sends_what_it_declares_it_was_produced_from(password: Path) -> None:
    """Fails when a profile that maps `labels` or `derived_from_run` does not send what
    the row declares, an empty array included (content from outside Loom), when one that
    maps neither sends either, or when a value that is no array of strings costs more
    than its row."""
    rows = [
        Row("a", START_MS, labels=["handbook"], run="run-7"),
        Row("b", START_MS + 1000, labels=[]),
        Row("c", START_MS + 2000, labels=["handbook", 7]),
    ]
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "labels", "derived_from_run"))
    puts = {put["document_id"]: put for put in loom.sent("put")}
    assert (puts["a"]["labels"], puts["a"]["derived_from_run"]) == (["handbook"], "run-7")
    assert puts["b"]["labels"] == [] and "derived_from_run" not in puts["b"]
    assert "c" not in puts and report.counts["uploaded"] == 2
    (_, body, _) = next(sent for sent in table.sent if sent[0] == "body")
    assert "`read_from` AS labels" in body and "`run_id` AS derived_from_run" in body

    table, loom = Table([Row("a", START_MS, labels=["handbook"], run="run-7")]), _Held()
    await _turn(loom, table, profile(password))
    (put,) = loom.sent("put")
    assert not {"labels", "derived_from_run"} & set(put)


@pytest.mark.parametrize(
    "key", ['"' * 2048, "\\" * 2048, "\x01" * 2048, "é" * 1024, "\U0001f600" * 512, "a" * 2048]
)
async def test_checkpoint_fits_4096_with_longest_ids(password: Path, key: str) -> None:
    """Fails when the checkpoint of a walk and a listing by change that each stopped
    after a row whose id is at the bound of a copy's id is longer than the 4096 bytes a
    commit takes, so the turn that lists them never commits and the listing never
    passes them, when it drops the walk's id, when two shorter ids are not both kept, or
    when the calls after it do not name every row once."""
    other = "z" * 2048
    table = Table([Row(key, START_MS), Row(other, START_MS + 1)])
    held = profile(password, page_rows=1)
    (walked,) = await _pages(table.reader(held, pages_per_call=1))
    assert _ids([walked]) == [other]
    (changed,) = await _pages(table.reader(held, pages_per_call=1), walked.checkpoint)
    assert _ids([changed]) == [key] and changed.more
    assert len(changed.checkpoint.encode()) <= 4096
    # The listing by change keeps only its time, and starts LOOKBACK_MS before it.
    cursor = table_reader._decode(changed.checkpoint)
    assert cursor == table_reader._Cursor(up=(START_MS, ""), down=(START_MS + 1, other))
    rest = await _pages(table.reader(held), changed.checkpoint)
    # The walk passes the row the listing by change named, without naming it again.
    assert _ids(rest) == [key, other]
    assert _cursors(table, "walk")[-2:] == [
        (table_reader._stamp(START_MS + 1), other),
        (table_reader._stamp(START_MS), key),
    ]
    # Two ids a commit holds are both kept.
    both = table_reader._Cursor(up=(START_MS, key[:300]), down=(START_MS + 1, "b" * 300))
    assert table_reader._decode(table_reader._encode(both)) == both


async def test_a_row_with_an_unusable_value_costs_that_row_and_not_the_turn(
    password: Path,
) -> None:
    """Fails when a row whose body is NULL ends the turn, so the rows listed after it
    are never uploaded, when that row is uploaded, or when a NULL title, link, date or
    revision, or a date before 1970, costs a row its upload."""
    rows = _rows(4)
    rows[1].body = None
    rows[2].title = rows[2].link = rows[2].revision = rows[2].date = None
    rows[3].date = -86_400_000
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "date", "revision"))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["listed"], report.counts["uploaded"], report.counts["failed"]) == (
        4,
        3,
        1,
    )
    puts = {put["document_id"]: put for put in loom.sent("put")}
    assert sorted(puts) == ["row-1", "row-3", "row-4"]
    bare = puts["row-3"]
    assert (bare["title"], bare["source_link"], bare["modified_at"]) == ("row-3", "", "")
    # Without a revision of its own, the row's time names its content.
    assert bare["revision"] == str(START_MS + 3000)
    assert puts["row-4"]["modified_at"] == ""


async def test_a_listed_row_is_judged_against_the_item_floor_by_the_date_it_uploads(
    password: Path,
) -> None:
    """Fails when the listing gives a row the time it was written (`updated_at`) rather
    than the date its upload carries: a row dated on the claim's floor but written before
    it is never fetched until it is written again, and one dated before the floor but
    written after it is fetched though the server stores nothing of it."""
    floor = START_MS + 86_400_000
    rows = _rows(2)
    rows[0].date = floor  # written before the floor, dated on it
    rows[1].at = floor + 1000  # written after the floor, dated before it
    table, loom = Table(rows), _Held()
    loom.item_floor = "2026-01-06T00:00:00.000Z"
    report = await _turn(loom, table, profile(password, "date"))
    assert (report.error, report.listing) == ("", "complete")
    assert [values["id"] for values in table.of("body")] == ["row-1"]
    assert [put["document_id"] for put in loom.sent("put")] == ["row-1"]
    assert report.kept_out == 1


async def test_a_row_over_the_upload_bound_is_counted_and_the_turn_goes_on(
    password: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a body over the bound of a copy is read into the worker, ends the
    turn or is counted as a failure, or when a link a copy may not store (plain
    text, a space, a backslash, a control character or a user name, even an empty
    one) fails the row's upload."""
    monkeypatch.setattr(table_reader, "MAX_TEXT_BYTES", 30)
    refused = [
        "https://example.com/a b",
        "https://@example.com/a",
        "https://example.com/a\\b",
        "https://example.com/a\x7fb",
        "https://user@example.com/a",
        "https://[example.com/a",
    ]
    rows = _rows(3 + len(refused))
    rows[1].body = "A body that is longer than the bound of thirty bytes."
    rows[2].link, rows[2].date = "http://plain.example.com/3", START_MS + 86_400_000
    for row, link in zip(rows[3:], refused, strict=True):
        row.link = link
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "date"))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["too_large"], report.counts["uploaded"], report.counts["failed"]) == (
        1,
        2 + len(refused),
        0,
    )
    assert {values["text_bytes"] for values in table.of("body")} == {"30"}
    puts = {put["document_id"]: put for put in loom.sent("put")}
    assert [puts[row.id]["source_link"] for row in rows[2:]] == [""] * (1 + len(refused))
    # The document's date is the mapped `date` column, not the row's write time.
    assert puts["row-3"]["modified_at"] == "2026-01-06T00:00:00+00:00"
    # A link the put stores is uploaded as the row has it.
    assert put_link("https://example.com/a?b=c#d") == "https://example.com/a?b=c#d"


_CONTACT = {"email": "Pat@Example.com", "phone": "+1 555 0100"}


async def test_a_row_profile_reads_and_sends_only_the_columns_it_keeps(password: Path) -> None:
    """Fails when a column the field profile does not keep is read from the table or
    reaches a put, when a kept value leaves unredacted, or when a row without a kept
    body is not sent as the rendering of its record."""
    rows = _rows(2, title="Row title", extra={"contact": _CONTACT, "notes": "call back"})
    fields = {"keep": ["item_id", "title", "contact.email"], "redact": {"contact.email": "domain"}}
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "tags", fields=fields))
    assert (report.error, report.counts["uploaded"]) == ("", 2)
    # The phone of each row; a column the profile does not keep is never read.
    assert (report.counts["fields_dropped"], report.counts["redactions_domain"]) == (2, 2)
    statement = next(text for kind, text, _ in table.sent if kind == "body")
    for column in ("`body`", "`link`", "`tags`", "`notes`"):
        assert column not in statement, column
    puts = {put["document_id"]: put for put in loom.sent("put")}
    # The record's columns in the sorted order of the columns the keep paths name, which
    # the statement selects them in, not the order the paths are written in.
    assert puts["row-1"]["payload"] == (
        "contact.email: example.com\nitem_id: row-1\ntitle: Row title"
    )
    assert (puts["row-1"]["title"], puts["row-1"]["mime_type"]) == ("Row title", "text/plain")
    assert puts["row-1"]["tags"] == []
    sent = json.dumps(loom.sent("put"))
    for left_out in ("Pat@", "555", "call back", "whole text"):
        assert left_out not in sent, left_out


async def test_a_kept_body_is_the_text_and_a_row_the_profile_refuses_is_not_sent(
    password: Path,
) -> None:
    """Fails when a kept body column is not the copy's text, a redacted title leaves as
    it was, or a row the profile cannot be applied to is sent or ends the turn."""
    rows = _rows(2, title="Row title", extra={"contact": {"email": "Pat@Example.com"}})
    rows[1].extra = {"contact": "Pat@Example.com"}
    fields = {
        "keep": ["item_id", "title", "body", "contact"],
        "redact": {"title": "mask", "contact.email": "mask"},
    }
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, body_format="markdown", fields=fields))
    assert (report.error, report.counts["uploaded"], report.counts["failed"]) == ("", 1, 0)
    assert report.counts["profile_refused"] == 1
    (put,) = loom.sent("put")
    assert (put["document_id"], put["payload"]) == ("row-1", "The whole text of row 1.")
    assert (put["title"], put["mime_type"]) == ("masked", "text/markdown")
    assert "Pat@" not in json.dumps(put)


@pytest.mark.parametrize("left", ["notes", "body"])
async def test_a_row_whose_kept_columns_pass_the_text_bound_is_too_large_alone(
    password: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """Fails when a row whose kept columns take more than the text bound together as JSON
    is read whole, which an answer past MAX_RESULT_BYTES turns into `upstream_unavailable`
    at that row on every turn, instead of counting that one row `too_large` with the turn
    going on: a kept column other than the body past the bound alone, or the body and
    another kept column each under it alone. The bound is the JSON the answer writes,
    not the bytes the columns hold: an array of an enum with a long name holds a byte an
    element and writes that name."""
    monkeypatch.setattr(table_reader, "MAX_TEXT_BYTES", 100)
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].extra = {"notes": "n" * (101 if left == "notes" else 50)}
    if left == "body":
        rows[0].body = "b" * 50
    table, loom = Table(rows), _Held()
    held = profile(password, fields={"keep": ["item_id", "body", "notes"]})
    report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["too_large"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]
    statement = next(text for kind, text, _ in table.sent if kind == "body")
    assert statement.count("defaultValueOfArgumentType(") == 3
    kept = ", ".join(f"`feed`.`documents`.`{name}`" for name in ("body", "item_id", "notes"))
    bound = f"length(toJSONString(tuple({kept}))) > {{text_bytes:UInt64}}"
    assert statement.count(bound) == 4 and "byteSize(" not in statement
    assert {values["text_bytes"] for values in table.of("body")} == {"100"}


@pytest.mark.parametrize(
    "fields",
    [None, {"keep": ["item_id", "body"]}, {"keep": ["item_id", "notes"]}],
    ids=["body", "kept-body", "rendered"],
)
async def test_a_row_whose_text_is_not_utf8_fails_alone(
    password: Path, fields: dict[str, Any] | None
) -> None:
    """Fails when half of a surrogate pair in a row's text, which ClickHouse's answer
    carries as the bytes the table holds, ends the turn instead of failing that one row:
    in the body, in a kept body column, or in a kept column the text is rendered from."""
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].body = "half \ud800 of a pair"
    rows[0].extra = {"notes": "half \ud800 of a pair"}
    table, loom = Table(rows), _Held()
    held = profile(password) if fields is None else profile(password, fields=fields)
    report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]


@pytest.mark.parametrize(
    "fields",
    [None, {"keep": ["item_id", "title", "body", "link", "tags"]}],
    ids=["unprofiled", "profiled"],
)
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("title", "half \ud800 of a pair"),
        ("link", "https://docs.example.com/\ud800"),
        ("tags", ["area/\ud800"]),
        ("revision", "sha-\ud800"),
    ],
    ids=["title", "link", "tag", "revision"],
)
@pytest.mark.parametrize("stored", [None, "sha-0"], ids=["new", "held"])
async def test_a_row_whose_title_link_tag_or_revision_is_not_utf8_fails_alone(
    password: Path, fields: dict[str, Any] | None, column: str, value: Any, stored: str | None
) -> None:
    """Fails when half of a surrogate pair in a row's title, link, tag or revision, which
    ClickHouse's answer carries as the bytes the table holds, ends the turn instead of
    failing that one row: the put's JSON cannot write it, and the engine folds a field
    profile into a listed revision before any fetch. A listed revision that is no UTF-8
    is none, and a copy the source holds of the row stays as it is: the removal check
    finds the row present."""
    rows = _rows(2, revision="sha-1", tags=["area/search"])
    setattr(rows[0], column, value)
    table, loom = Table(rows), _Held()
    if stored is not None:
        # Older than any revision the row lists, so the row is fetched.
        loom.copies["row-1"] = stored
    held = profile(password, "revision", "tags", **({} if fields is None else {"fields": fields}))
    report = await _turn(loom, table, held, http=True)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]
    assert (loom.retired, loom.copies.get("row-1")) == ([], stored)
    walked, _ = await _pages(table.reader(held))
    listed = "" if column == "revision" else "sha-1"
    assert [item.revision for item in walked.items] == ["sha-1", listed]


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
async def test_a_row_whose_rendering_would_write_a_non_finite_number_fails_alone(
    password: Path, number: float
) -> None:
    """Fails when NaN or an infinity in a kept column the text is rendered from, which
    an answer's JSON may carry as a token, ends the turn instead of failing that one
    row."""
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].extra = {"notes": number}
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, fields={"keep": ["item_id", "notes"]}))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]


async def test_a_kept_column_the_table_lacks_ends_the_turn_before_any_read(
    password: Path,
) -> None:
    """Fails when a column a field profile keeps, which the table does not have, passes
    the columns check, so the turn lists and each row's read fails at the table, instead
    of ending the turn at its start `mapping_changed` with the column named; or when a
    kept column the table has fails the check."""
    held = profile(password, fields={"keep": ["item_id", "notes"]})
    rows = _rows(2, extra={"notes": "A note."})
    table, loom = Table(rows), _Held()
    table.described = {name: kind for name, kind in described(held).items() if name != "notes"}
    report = await _turn(loom, table, held)
    assert (report.error, report.counts["listed"], loom.sent("put")) == ("mapping_changed", 0, [])
    kit = loom.sent("commit")[-1]["table_contract"]["kit"]
    assert (kit["passed"], kit["check"]) == (False, "columns")
    assert kit["detail"] == "kept column notes is missing or not granted to the user"
    assert table.kinds() == ["readonly"]

    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, held)
    assert (report.error, report.listing, report.counts["uploaded"]) == ("", "complete", 2)


@pytest.mark.parametrize("keep", [["item_id", "contact-info"], ["item_id", "1st.email"]])
def test_a_row_profile_keeps_columns_by_their_names(password: Path, keep: list[str]) -> None:
    held = profile(password, fields={"keep": keep})
    with pytest.raises(ValueError):
        TableSource(held)
    TableSource(profile(password, fields={"keep": ["item_id", "contact.email"]}))


async def test_a_private_address_is_refused_unless_the_profile_allows_it(password: Path) -> None:
    """Fails when a statement goes to an address inside a private network or on this
    machine under a profile that does not allow one, goes anywhere but the one
    address the origin's name resolved to, or goes over plain text to an address
    that is not this machine's."""
    private = ipaddress.ip_address("10.0.0.5")
    loopback = ipaddress.ip_address("127.0.0.1")

    def resolver(address: Any) -> Any:
        async def resolve(host: str) -> Any:
            return address

        return resolve

    for address in (private, loopback, None):
        table = Table(_rows(1))
        reader = table.reader(profile(password), resolve=resolver(address))
        assert await _refused(_pages(reader)) == "upstream_unavailable"
        assert table.requests == []

    table = Table(_rows(1))
    allowed = profile(password, allow_private_address=True)
    assert _ids(await _pages(table.reader(allowed, resolve=resolver(private)))) == ["row-1"]
    for request in table.requests:
        assert (request.url.scheme, request.url.host, request.url.port) == (
            "https",
            "10.0.0.5",
            8443,
        )
        assert request.headers["host"] == "clickhouse.example.com:8443"
        assert request.extensions["sni_hostname"] == "clickhouse.example.com"

    # The public address the name resolved to is the one every statement goes to.
    table = Table(_rows(1))
    reader = table.reader(profile(password))
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    assert table.resolved == ["clickhouse.example.com"]
    assert {request.url.host for request in table.requests} == {str(PIN)}

    # Plain text is for this machine alone: the parser admits an http origin only at a
    # loopback address, and the reader asks it only when the profile allows the address.
    local = document(password, origin="http://127.0.0.1:8123")
    table = Table(_rows(1))
    assert (
        await _refused(
            _pages(
                table.reader(parse_profile(json.dumps(local).encode()), resolve=resolver(loopback))
            )
        )
        == "upstream_unavailable"
    )
    local["allow_private_address"] = True
    held = parse_profile(json.dumps(local).encode())
    assert _ids(await _pages(table.reader(held, resolve=resolver(loopback)))) == ["row-1"]
    assert {str(request.url.copy_with(query=None)) for request in table.requests} == {
        "http://127.0.0.1:8123"
    }
    # An http origin whose address turns out not to be this machine's is not asked.
    table = Table(_rows(1))
    assert (
        await _refused(_pages(table.reader(held, resolve=resolver(private))))
        == "upstream_unavailable"
    )
    assert table.requests == []
    for origin in ("http://clickhouse.example.com:8123", "http://10.0.0.5:8123"):
        with pytest.raises(ValueError):
            parse_profile(json.dumps(document(password, origin=origin)).encode())
    with pytest.raises(ValueError):
        parse_profile(
            json.dumps(
                {
                    "reader": "pages",
                    "origin": "http://127.0.0.1:8123",
                    "credential_file": "/run/key",
                }
            ).encode()
        )
    # The resolver follows the profile: public addresses only, unless it allows others.
    assert TableSource(profile(password))._resolve is resolve_public_address
    assert TableSource(allowed)._resolve is table_reader._any_address
    assert await table_reader._any_address("10.0.0.5") == private
    # A profile names an origin, and no bearer credential beside its password file.
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**document(password), "origin": None}).encode()))
    with pytest.raises(ValueError):
        TableSource(profile(password, credential_file="/run/credentials/key"))


async def test_the_worker_runs_the_table_reader_and_builds_no_transport_before_a_turn(
    password: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the worker does not run the `table` reader, when holding a profile
    opens a transport before its first turn, or when the transport the reader built
    reads the process's proxy settings or stays open after the backend closed."""
    assert service_backend.READERS["table"] is TableSource
    built: list[dict[str, Any]] = []
    closed: list[int] = []

    class _Opened(httpx.AsyncBaseTransport):
        def __init__(self, **options: Any) -> None:
            built.append(options)

        async def aclose(self) -> None:
            closed.append(1)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _Opened)
    held = profile(password)
    backend = ServiceBackend([held])
    assert (backend.readers, backend.digests, built) == (["table"], [held.digest], [])
    binding = dataclasses.replace(BINDING, profile_digest=held.digest)
    await backend.bind(binding)
    await backend.bind(binding)
    assert built == [{"retries": 0, "trust_env": False}]
    await backend.aclose()
    assert closed == [1]
    # A profile's every key is inside the digest an administrator approves.
    assert profile(password, allow_private=True).digest != held.digest
    assert profile(password, namespaces=["team", "other"]).digest != held.digest


async def test_an_outage_mid_listing_resumes_from_the_checkpoint(password: Path) -> None:
    """Fails when a turn whose third walk page answers 503 does not end
    `upstream_unavailable`, when the turn after it walks again from the newest row,
    when a copy is retired before one turn walked the table whole, or when the import
    of every row does not complete."""
    table, loom = Table(_rows(9, apart_ms=100_000)), _Held()
    held = profile(password, page_rows=2)
    # A copy of a row the table does not hold: only a whole listing may retire it.
    loom.copies["row-0"] = "r"
    table.instead[("walk", 3)] = httpx.Response(503)

    first = await _turn(loom, table, held)
    assert (first.error, first.listing) == ("upstream_unavailable", "partial")
    assert (first.counts["uploaded"], first.retired, loom.retired) == (4, 0, [])
    # The checkpoint holds each id in base64: the walk's first row, where the listing
    # by change starts, and the row the walk stopped after.
    newest, walked = START_MS + 900_000, START_MS + 600_000
    resumed = {
        "v": 2,
        "up": [newest, "cm93LTk="],
        "down": [walked, "cm93LTY="],
        "walked": False,
    }
    assert json.loads(loom.checkpoint) == resumed

    del table.sent[:]
    second = await _turn(loom, table, held)
    assert _cursors(table, "listing") == [(table_reader._stamp(newest), "row-9")]
    assert _cursors(table, "walk") == [
        (table_reader._stamp(walked), "row-6"),
        (table_reader._stamp(START_MS + 400_000), "row-4"),
        (table_reader._stamp(START_MS + 200_000), "row-2"),
    ]
    assert (second.error, second.counts["uploaded"], second.counts["listed"]) == ("", 5, 5)
    assert sorted(loom.copies) == ["row-0", *(f"row-{n}" for n in range(1, 10))]
    # The walk one turn started and a later one ended named only its rest: no copy goes.
    assert (second.listing, second.retired, loom.retired) == ("complete", 0, [])

    # The next full listing walks the table whole, uploads nothing, and only then is
    # the copy of the absent row retired.
    del table.sent[:]
    third = await _turn(loom, table, held)
    assert (third.listing, third.counts["unchanged"], third.counts["uploaded"]) == (
        "complete",
        9,
        0,
    )
    assert table.of("walk")[0]["at"] == _TOP[0] and table.of("body") == []
    # The table is asked about the one copy the walk did not name, and holds no row of it.
    assert table.of("held") == [{"id_0": "row-0"}]
    assert loom.retired == ["row-0"]


async def test_walk_is_newest_first(password: Path) -> None:
    """Fails when a full listing names the rows oldest first, when a walk does not go
    on below the last row it passed, when its first statement starts below the newest
    time a table may hold, or when the listing by change after it lists again a row the
    walk's first page named."""
    table = Table(_rows(5, apart_ms=100_000))
    pages = await _pages(table.reader(profile(password, page_rows=2)))
    assert [[item.id for item in page.items] for page in pages] == [
        ["row-5", "row-4"],
        ["row-3", "row-2"],
        ["row-1"],
        [],
    ]
    assert _cursors(table, "walk") == [
        _TOP,
        (table_reader._stamp(START_MS + 400_000), "row-4"),
        (table_reader._stamp(START_MS + 200_000), "row-2"),
    ]
    # Once the walk ended, the call lists by change after its first row.
    assert _cursors(table, "listing") == [(table_reader._stamp(START_MS + 500_000), "row-5")]
    assert [(page.more, page.complete) for page in pages] == [
        (True, False),
        (True, False),
        (True, False),
        (False, True),
    ]
    assert json.loads(pages[-1].checkpoint) == {
        "v": 2,
        "up": [START_MS + 500_000, ""],
        "down": None,
        "walked": False,
    }


async def test_a_call_from_any_checkpoint_lists_the_rest_of_the_call(password: Path) -> None:
    """Fails when a call that goes on from the checkpoint of a page of a full call, over a
    table nobody wrote in between, names other rows than the pages after that one, or in
    another order, as a listing by change that started a minute before the walk's first
    row would: a resumed listing must name what the call it resumes had left."""
    table, held = Table(_rows(5)), profile(password, page_rows=2)
    pages = await _pages(table.reader(held))
    assert [_ids([page]) for page in pages] == [
        ["row-5", "row-4"],
        ["row-3", "row-2"],
        ["row-1"],
        [],
    ]
    for at, page in enumerate(pages[:-1]):
        rest = await _pages(table.reader(held), page.checkpoint)
        assert _ids(rest) == _ids(pages[at + 1 :]), at


async def test_incremental_leg_catches_edit_during_walk(password: Path) -> None:
    """Fails when a row edited during a walk that spans calls, before the walk reached
    its old place, is not listed at its new revision by the next call's listing by
    change, so no listing names its edit until the next walk, or when that call does
    not go on with the walk where it stopped."""
    rows = _rows(6, apart_ms=100_000)
    table, held = Table(rows), profile(password, page_rows=2)
    (first,) = await _pages(table.reader(held, pages_per_call=1))
    assert _ids([first]) == ["row-6", "row-5"] and first.more
    # Row 2, below the walk's cursor, is edited: its time moves past the walk's start.
    edited = START_MS + 630_000
    rows[1].at = edited

    pages = await _pages(table.reader(held), first.checkpoint, full=False)
    changed, *walked = pages
    # The listing by change starts after the walk's first row, which it names no more.
    assert _cursors(table, "listing") == [(table_reader._stamp(START_MS + 600_000), "row-6")]
    assert [(item.id, item.revision) for item in changed.items] == [("row-2", str(edited))]
    assert _ids(walked) == ["row-4", "row-3", "row-1"]
    assert _cursors(table, "walk")[1] == (table_reader._stamp(START_MS + 500_000), "row-5")
    # The next call lists by change from a minute before the edit.
    assert json.loads(pages[-1].checkpoint)["up"] == [edited, ""]


async def test_a_call_that_goes_on_with_a_walk_names_each_row_once(password: Path) -> None:
    """Fails when a call that goes on with a walk names again, in the walk, a row its
    listing by change named, as when the walk stopped within a minute of the table's
    newest row: the engine would look up and count the row twice. Fails too when the
    walk does not pass those rows to its end."""
    table, held = Table(_rows(6)), profile(password, page_rows=2)
    (first,) = await _pages(table.reader(held, pages_per_call=1))
    assert _ids([first]) == ["row-6", "row-5"] and first.more
    # The next call finds no change after row 6 and walks on to row 3. Its listing by
    # change ended, so the call after it starts that listing a minute before row 6.
    cut = await _pages(table.reader(held, pages_per_call=2), first.checkpoint, full=False)
    assert _ids(cut) == ["row-4", "row-3"] and cut[-1].more

    del table.sent[:]
    pages = await _pages(table.reader(held), cut[-1].checkpoint, full=False)
    assert _ids(pages) == [f"row-{n}" for n in range(1, 7)]
    # The walk goes on below row 3 and passes rows 2 and 1 without naming them.
    assert _cursors(table, "walk") == [
        (table_reader._stamp(START_MS + 3000), "row-3"),
        (table_reader._stamp(START_MS + 1000), "row-1"),
    ]
    assert json.loads(pages[-1].checkpoint)["down"] is None and not pages[-1].more


async def test_walk_spanning_calls_never_complete(password: Path) -> None:
    """Fails when a walk one call started and a later call ended marks a page
    complete, so the absence check judges a listing that did not name every row the
    table held while it ran, or when the call that ends it leaves `more` true."""
    table, held = Table(_rows(6, apart_ms=100_000)), profile(password, page_rows=2)
    first = await _pages(table.reader(held, pages_per_call=2))
    assert [(page.complete, page.more) for page in first] == [(False, True), (False, True)]
    rest = await _pages(table.reader(held), first[-1].checkpoint)
    assert _ids(rest) == ["row-2", "row-1"]
    assert [(page.complete, page.more) for page in rest] == [
        (False, True),
        (False, True),
        (False, False),
    ]
    assert json.loads(rest[-1].checkpoint)["down"] is None
    # A full call after the walk ended starts the next one.
    again = await _pages(table.reader(held), rest[-1].checkpoint)
    assert _ids(again)[:2] == ["row-6", "row-5"] and again[-1].complete


async def test_walk_in_one_call_complete_after_final_leg(password: Path) -> None:
    """Fails when a call that started a walk and ended it marks a page complete before
    it listed by change to the end after it, or when a row edited while the walk ran,
    before the walk reached its old place, is not named by that call, so the absence
    check would retire the copy of a row the table holds."""
    rows = _rows(4, apart_ms=100_000)
    table, held = Table(rows), profile(password, page_rows=2)
    listing = table.reader(held).list_since(None, full=True, deadline=_soon())
    pages = [await anext(listing)]
    assert _ids(pages) == ["row-4", "row-3"]
    edited = START_MS + 410_000
    rows[0].at = edited
    pages += [page async for page in listing]
    assert [[item.id for item in page.items] for page in pages] == [
        ["row-4", "row-3"],
        ["row-2"],
        ["row-1"],
    ]
    assert pages[2].items[0].revision == str(edited)
    assert [page.complete for page in pages] == [False, False, True]


async def test_a_full_call_goes_on_with_the_listing_by_change_a_walk_left(password: Path) -> None:
    """Fails when the call whose page bound cut the listing by change after its walk is
    complete, or when the full call after it walks again, which the same bound cuts at
    the same place every turn so the full listing never ends; when that call does not
    end the listing by change with `more` false, or when the full call after it does
    not start the next walk."""
    table = Table(_rows(4, apart_ms=100_000))
    held = profile(password, page_rows=2)

    def write() -> None:
        # Rows written while the walk runs, more than one page after its first row.
        table.rows += [Row(f"row-{n}", START_MS + n * 100_000) for n in range(5, 9)]

    table.before[("walk", 2)] = write
    first = await _pages(table.reader(held, pages_per_call=4))
    assert table.kinds()[1:] == ["walk", "walk", "walk", "listing"]
    assert _ids(first) == ["row-4", "row-3", "row-2", "row-1", "row-5", "row-6"]
    assert [(page.complete, page.more) for page in first][-1] == (False, True)
    cut = json.loads(first[-1].checkpoint)
    assert (cut["down"], cut["walked"]) == (None, True)

    del table.sent[:]
    rest = await _pages(table.reader(held, pages_per_call=4), first[-1].checkpoint)
    assert "walk" not in table.kinds() and _ids(rest) == ["row-7", "row-8"]
    assert [(page.complete, page.more) for page in rest] == [(False, True), (False, False)]
    assert json.loads(rest[-1].checkpoint)["walked"] is False

    del table.sent[:]
    again = await _pages(table.reader(held, pages_per_call=4), rest[-1].checkpoint)
    assert _cursors(table, "walk")[0] == _TOP and again[-1].more


@pytest.mark.parametrize(
    ("marks", "allow_private", "retired"),
    [
        ({}, False, []),
        ({"private": 1}, True, []),
        ({"deleted": 1}, False, ["row-1"]),
        ({"private": 1}, False, ["row-1"]),
        ({"private": None}, False, ["row-1"]),
    ],
)
async def test_a_copy_an_edit_moved_past_the_walk_is_kept_unless_marked(
    password: Path, marks: dict[str, Any], allow_private: bool, retired: list[str]
) -> None:
    """Fails when a full turn retires the copy of a row that an edit moved, while the
    walk ran, above the walk's cursor and to a time before its first row, or keeps it
    when the edit also marked the row deleted, or private under a profile that does not
    allow private rows: neither leg names the row, a row the call names twice keeps the
    snapshot's count, and only the table, asked by id, shows whether the source may
    still read it."""
    rows = _rows(4, apart_ms=100_000)
    held = profile(password, "deleted", "private", page_rows=2, allow_private=allow_private)
    table, loom = Table(rows), _Held()
    first = await _turn(loom, table, held)
    assert (first.listing, len(loom.copies)) == ("complete", 4)
    assert table.of("held") == []

    def edit() -> None:
        # A time between row 3's and row 4's, with `marks`.
        for name, value in {"at": START_MS + 320_000, **marks}.items():
            setattr(rows[0], name, value)
        # Row 4, which the walk named, edited too: the listing by change names it again.
        rows[3].at = START_MS + 450_000

    # Row 1 is edited once the walk's first page named rows 4 and 3.
    del table.sent[:]
    table.before[("walk", 2)] = edit
    second = await _turn(loom, table, held)
    # Rows 4, 3 and 2, and row 4 again at its new time.
    assert (second.listing, second.counts["listed"]) == ("complete", 4)
    assert table.of("held") == [{"id_0": "row-1"}]
    assert (second.retired, loom.retired) == (len(retired), retired)
    assert sorted(loom.copies) == [r.id for r in rows if r.id not in retired]


async def test_a_row_before_1970_is_not_walked(password: Path) -> None:
    """Fails when the walk reaches a row whose time is before 1970, which has no
    milliseconds since 1970 for a cursor to hold, so every walk ends
    `upstream_unavailable` at the table's oldest rows."""
    table = Table([Row("old", -86_400_000), *_rows(2)])
    pages = await _pages(table.reader(profile(password)))
    assert _ids(pages) == ["row-2", "row-1"] and pages[-1].complete


@pytest.mark.parametrize(
    "checkpoint",
    [
        '{"at":1767571204000,"id":"cm93LTQ=","more":true,"whole":true}',
        '{"at":1767571204000,"id":"","more":false,"whole":false}',
        '{"v":3,"up":[0,""],"down":null,"walked":false}',
        '{"v":2,"up":[0,""],"down":null}',
        '{"v":2,"up":[0,""],"down":null,"walked":false,"more":true}',
        '{"v":2,"up":[0,""],"down":null,"walked":1}',
        '{"v":2,"up":[0,"not base64"],"down":null,"walked":false}',
        '{"v":2,"up":[-1,""],"down":null,"walked":false}',
        '{"v":2,"up":null,"down":null,"walked":false}',
        '{"v":2,"up":[0,""],"down":[1],"walked":false}',
        "[]",
        "not json",
        "",
    ],
)
async def test_v1_checkpoint_starts_a_walk(password: Path, checkpoint: str) -> None:
    """Fails when a checkpoint of the earlier version, finished or not, or one this
    reader did not write, is read as a cursor instead of starting a walk, by a call
    that is not full too."""
    table = Table(_rows(3))
    pages = await _pages(table.reader(profile(password)), checkpoint, full=False)
    assert table.kinds()[1] == "walk" and _cursors(table, "walk")[0] == _TOP
    assert _ids(pages) == ["row-3", "row-2", "row-1"] and pages[-1].complete


_PDF = b"%PDF-1.7 the deck of the quarter"
_AUDIO = b"ID3 two people talking about the plan"


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    return credential(tmp_path / "objects.json")


def _manifest(password: Path, key_file: Path, *optional: str, **keys: Any) -> Profile:
    return object_profile(password, objects_block(key_file), *optional, **keys)


def _object_row(row_id: str, at: int, key: str, data: bytes, **keys: Any) -> Row:
    """A manifest row naming `data` at `key` in the store's bucket."""
    return Row(
        row_id,
        at,
        body=None,
        title=keys.pop("title", f"Title of {row_id}"),
        object_uri=keys.pop("object_uri", f"s3://team-recordings/{key}"),
        media_type=keys.pop("media_type", "application/pdf"),
        size_bytes=keys.pop("size_bytes", len(data)),
        object_sha256=keys.pop("object_sha256", hashlib.sha256(data).hexdigest().upper()),
        **keys,
    )


def _store(*objects: tuple[str, bytes]) -> Bucket:
    store = Bucket()
    for key, data in objects:
        store.put(key, data)
    return store


def test_a_profile_of_objects_maps_its_object_columns_and_no_body(
    password: Path, key_file: Path
) -> None:
    """Fails when a worker starts with a profile of objects that lacks its store or an
    object column, keeps a body, a per-row format, links, facets or a field profile, or a
    profile of text that names a store or an object column, or when the refusal names a
    value."""
    block = objects_block(key_file)
    good = object_document(password, block)
    TableSource(parse_profile(json.dumps(good).encode()))

    def without(column: str) -> dict[str, Any]:
        columns = {name: value for name, value in good["columns"].items() if name != column}
        return {**good, "columns": columns}

    wrong = [
        {key: value for key, value in good.items() if key != "objects"},
        *(
            without(column)
            for column in ("object_uri", "media_type", "size_bytes", "content_sha256")
        ),
        {**good, "columns": {**good["columns"], "body": "body"}},
        {**good, "columns": {**good["columns"], "body_format": "body_format"}},
        {**good, "columns": {**good["columns"], "links": "links"}},
        {**good, "columns": {**good["columns"], "facets": "facets"}},
        {**good, "fields": {"keep": ["title"]}},
        document(password, objects=block),
        document(password, "recording_link"),
        {**document(password), "columns": {**document(password)["columns"], "object_uri": "uri"}},
        {key: value for key, value in good.items() if key != "body_format"},
        object_document(password, {**block, "credential_file": "objects.json"}),
    ]
    for held in wrong:
        with pytest.raises(ValueError) as refused:
            ServiceBackend([parse_profile(json.dumps(held).encode())])
        assert str(key_file) not in str(refused.value) and str(password) not in str(refused.value)


async def test_an_object_column_of_another_type_ends_a_manifest_turn_before_any_read(
    password: Path, key_file: Path
) -> None:
    """Fails when a manifest whose size column the table holds as text passes the checks
    a turn runs before its first read, instead of ending the turn `mapping_changed` with
    `object_columns` and the column named; or when the turn lists a row or asks the
    store for an object."""
    held = _manifest(password, key_file)
    table = Table([_object_row("row-1", START_MS, "calls/deck.pdf", _PDF)])
    table.described = {**described(held), "size_bytes": "String"}
    store, loom = _store(("calls/deck.pdf", _PDF)), _Held()
    loom.features = ["originals"]

    report = await _turn(loom, table, held, store=store)

    assert (report.error, report.counts["listed"], loom.sent("put")) == ("mapping_changed", 0, [])
    kit = loom.sent("commit")[-1]["table_contract"]["kit"]
    assert (kit["passed"], kit["check"]) == (False, "object_columns")
    assert kit["detail"] == (
        "size_bytes (size_bytes) is String; admitted: UInt32, UInt64, Nullable(UInt32), "
        "Nullable(UInt64)"
    )
    assert table.kinds() == ["readonly"] and store.requests == []


async def test_an_object_row_is_read_by_one_statement_of_parameters(
    password: Path, key_file: Path
) -> None:
    """Fails when a value reaches the text of the object row's statement, the statement
    reads a body, or the listing does not read the object's SHA-256 a row without a
    revision is revised by."""
    table = Table([_object_row("row-1", START_MS, "calls/a.pdf", _PDF)])
    reader = table.reader(
        _manifest(password, key_file, "participants", "started_at", "recording_link")
    )

    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())

    assert table.kinds() == ["readonly", "walk", "listing", "count", "object"]
    _, statement, values = table.sent[-1]
    assert values == {"id": "row-1", "participants_bytes": "1000000"}
    assert " AS body" not in statement and "text_bytes" not in statement
    for read in (
        "toString(`feed`.`documents`.`object_uri`) AS object_uri",
        "lower(toString(`feed`.`documents`.`media_type`)) AS media_type",
        "toString(`feed`.`documents`.`size_bytes`) AS size_bytes",
        "lower(toString(`feed`.`documents`.`object_sha256`)) AS content_sha256",
        "toString(`feed`.`documents`.`recording_link`) AS recording_link",
        "length(`feed`.`documents`.`participants`) > {participants_bytes:UInt32} "
        "AS participants_too_large",
    ):
        assert read in statement
    sha256 = "lower(toString(`feed`.`documents`.`object_sha256`)) AS content_sha256"
    for kind, listing, _ in table.sent:
        if kind in ("walk", "listing"):
            assert sha256 in listing


async def test_a_row_without_a_revision_is_revised_by_its_objects_sha256(
    password: Path, key_file: Path
) -> None:
    table = Table(
        [
            _object_row("row-1", START_MS, "calls/a.pdf", _PDF),
            _object_row("row-2", START_MS + 1, "calls/b.pdf", _PDF, revision="r-2"),
        ]
    )
    sha = hashlib.sha256(_PDF).hexdigest()

    pages = await _pages(table.reader(_manifest(password, key_file)))
    assert {item.id: item.revision for page in pages for item in page.items} == {
        "row-1": sha,
        "row-2": sha,
    }
    pages = await _pages(table.reader(_manifest(password, key_file, "revision")))
    assert {item.id: item.revision for page in pages for item in page.items} == {
        "row-1": sha,
        "row-2": "r-2",
    }
    fetched = await table.reader(_manifest(password, key_file)).fetch("row-1", deadline=_soon())
    assert fetched.revision == sha


async def test_each_manifest_row_names_the_checkpoint_after_it(
    password: Path, key_file: Path
) -> None:
    """Fails when a row of a profile of objects does not name the checkpoint after it,
    which a turn that gives up the row's file resumes from, when the listing resumed
    there names that row again or leaves out one after it, in the walk or in the listing
    by change, or when a row of a profile of text names one."""
    rows = [_object_row(f"row-{n}", START_MS + n, f"calls/{n}.pdf", _PDF) for n in (1, 2, 3)]
    table = Table(rows)
    reader = table.reader(_manifest(password, key_file))

    walk, changes = await _pages(reader)
    assert _ids([walk]) == ["row-3", "row-2", "row-1"] and changes.items == []
    after = [json.loads(item.checkpoint) for item in walk.items]
    top = [START_MS + 3, "cm93LTM="]
    assert after[0] == {"v": 2, "up": top, "down": top, "walked": False}
    assert [item["down"][0] for item in after] == [START_MS + 3, START_MS + 2, START_MS + 1]
    assert all(item["up"] == top for item in after)
    assert _ids(await _pages(reader, walk.items[0].checkpoint)) == ["row-2", "row-1"]
    assert _ids(await _pages(reader, walk.items[1].checkpoint, full=False)) == ["row-1"]

    table.rows += [_object_row(f"row-{n}", START_MS + n, f"calls/{n}.pdf", _PDF) for n in (4, 5)]
    later = await _pages(reader, changes.checkpoint, full=False)
    named = {item.id: item.checkpoint for page in later for item in page.items}
    assert json.loads(named["row-4"])["up"] == [START_MS + 4, "cm93LTQ="]
    assert _ids(await _pages(reader, named["row-4"], full=False)) == ["row-5"]

    text = await _pages(Table(_rows(2)).reader(profile(password)))
    assert [item.checkpoint for page in text for item in page.items] == ["", ""]


async def test_a_manifest_row_is_a_document_of_its_object(password: Path, key_file: Path) -> None:
    """Fails when the row's title, link, dates, file name, media type, size, SHA-256 or
    participants do not reach the document as the row states them, a link the put would
    refuse is kept, or the object's bytes are not those the store holds."""
    people = [{"name": "Ana Example", "email": "ana@example.com"}, {"name": "Bo"}]
    table = Table(
        [
            _object_row(
                "row-1",
                START_MS,
                "calls/2026/Board Review.MP3",
                _AUDIO,
                media_type="Audio/MPEG",
                link="https://media.example.com/row-1",
                started_at=START_MS - 3_600_000,
                recording_link="https://media.example.com/watch/1",
                participants=json.dumps(people),
                tags=["calls"],
            ),
            _object_row(
                "row-2",
                START_MS + 1,
                "talks/b.pdf",
                _PDF,
                title=None,
                recording_link="http://media.example.com/plain",
                participants="",
            ),
        ]
    )
    store = _store(("calls/2026/Board Review.MP3", _AUDIO), ("talks/b.pdf", _PDF))
    held = _manifest(password, key_file, "participants", "started_at", "recording_link", "tags")
    reader = table.source(held, object_transport=store, object_resolve=store.resolve).reader(
        BINDING
    )

    first = await reader.fetch("row-1", deadline=_soon())
    second = await reader.fetch("row-2", deadline=_soon())

    assert (first.title, first.link, first.text, first.tags) == (
        "Title of row-1",
        "https://media.example.com/row-1",
        "",
        ("calls",),
    )
    original = first.original
    assert original is not None
    assert (original.bucket, original.key, original.filename) == (
        "team-recordings",
        "calls/2026/Board Review.MP3",
        "Board Review.MP3",
    )
    assert (original.media_type, original.size_bytes) == ("audio/mpeg", len(_AUDIO))
    assert original.content_sha256 == hashlib.sha256(_AUDIO).hexdigest()
    assert original.started_at == "2026-01-04T23:00:00+00:00"
    assert original.recording_link == "https://media.example.com/watch/1"
    assert original.participants == (("Ana Example", "ana@example.com"), ("Bo", ""))
    assert second.title == "row-2" and second.original is not None
    assert (second.original.recording_link, second.original.participants) == ("", ())
    assert store.requests == []

    async with reader.open_original(original, deadline=_soon()) as body:  # type: ignore[attr-defined]
        assert b"".join([chunk async for chunk in body]) == _AUDIO
    assert len(store.requests) == 1


async def test_each_host_of_a_profiles_objects_reads_through_a_transport_of_its_own(
    password: Path, key_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two buckets addressed by host at one address share a transport, so a
    connection opened for one bucket's name could serve the other's, when a host's reads
    do not reuse its own transport, when a transport the reader class built reads proxy
    settings or retries, or when the class leaves one open once it is closed."""
    store = Bucket(virtual=True)
    opened: list[_Opened] = []

    class _Opened(httpx.AsyncBaseTransport):
        def __init__(self, **options: Any) -> None:
            self.options = options
            self.hosts: list[str] = []
            self.closed = False
            opened.append(self)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.hosts.append(request.extensions["sni_hostname"])
            return await store.handle_async_request(request)

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _Opened)
    buckets = [
        {"bucket": "team-recordings", "prefixes": ["calls/"]},
        {"bucket": "team-talks", "prefixes": ["talks/"]},
    ]
    block = objects_block(key_file, addressing="virtual", buckets=buckets)
    source = Table([]).source(object_profile(password, block), object_resolve=store.resolve)
    call = store.put("calls/a.mp3", _AUDIO)
    talk = store.put("talks/b.pdf", _PDF, bucket="team-talks")
    reader = source.reader(BINDING)

    for row in (call, talk, call):
        async with reader.open_original(row, deadline=_soon()) as body:  # type: ignore[attr-defined]
            assert b"".join([chunk async for chunk in body]) == store.objects[row.bucket, row.key]

    hosts = ["team-recordings.objects.example.com", "team-talks.objects.example.com"]
    assert [transport.hosts for transport in opened] == [[hosts[0], hosts[0]], [hosts[1]]]
    assert all(transport.options == {"retries": 0, "trust_env": False} for transport in opened)
    assert {request.url.host for request in store.requests} == {str(store.address)}
    await source.aclose()
    assert [transport.closed for transport in opened] == [True, True]


async def test_a_row_outside_the_profiles_buckets_makes_no_request(
    password: Path, key_file: Path
) -> None:
    """Fails when a row naming another bucket, or a key outside every prefix, reaches the
    store, or is not refused as `object_outside`."""
    rows = [
        Row("row-1", START_MS, body=None, object_uri="s3://other-bucket/calls/a.pdf"),
        Row("row-2", START_MS + 1, body=None, object_uri="s3://team-recordings/private/a.pdf"),
    ]
    for row in rows:
        row.media_type, row.size_bytes, row.object_sha256 = "application/pdf", 5, "a" * 64
    table, store = Table(rows), Bucket()
    held = _manifest(password, key_file)
    reader = table.source(held, object_transport=store, object_resolve=store.resolve).reader(
        BINDING
    )

    for row in rows:
        assert await _refused(reader.fetch(row.id, deadline=_soon())) == "object_outside"
    assert store.requests == [] and store.resolved == []


@pytest.mark.parametrize(
    "broken",
    [
        {"object_uri": "s3://team-recordings/calls/../a.pdf"},
        {"object_uri": None},
        {"media_type": "pdf"},
        {"media_type": "application/" + "x" * 250},
        {"media_type": None},
        {"size_bytes": 0},
        {"size_bytes": 2**41 + 1},
        {"size_bytes": "-5"},
        {"size_bytes": None},
        {"object_sha256": "a" * 63},
        {"object_sha256": "z" * 64},
        {"object_sha256": None},
        {"participants": "not json"},
        {"participants": json.dumps({"name": "Ana"})},
        {"participants": json.dumps([{"name": ""}])},
        {"participants": json.dumps([{"name": "Ana", "role": "host"}])},
        {"participants": json.dumps([{"name": "Ana", "email": "a" * 321}])},
        {"participants": json.dumps([{"name": "Ana"}] * 1001)},
        {"participants": json.dumps([{"name": "x" * 200, "email": "a@example.com"}] * 4000)},
    ],
)
async def test_an_object_value_the_contract_refuses_costs_that_row(
    password: Path, key_file: Path, broken: dict[str, Any]
) -> None:
    table = Table([_object_row("row-1", START_MS, "calls/a.pdf", _PDF, **broken)])
    reader = table.reader(_manifest(password, key_file, "participants"))
    assert await _refused(reader.fetch("row-1", deadline=_soon())) == "protocol"


async def test_a_recording_link_that_is_not_utf8_fails_its_row_alone(
    password: Path, key_file: Path
) -> None:
    """Fails when half of a surrogate pair in a row's recording link, which ClickHouse's
    answer carries as the bytes the table holds, ends the turn instead of failing that
    one row: the put's JSON cannot write it."""
    link = "https://media.example.com/\ud800"
    table = Table(
        [
            _object_row("row-1", START_MS, "calls/a.pdf", _PDF, recording_link=link),
            _object_row("row-2", START_MS + 1, "calls/b.pdf", _PDF),
        ]
    )
    store = _store(("calls/a.pdf", _PDF), ("calls/b.pdf", _PDF))
    loom = _Held()
    loom.features = ["originals"]
    held = _manifest(password, key_file, "recording_link")

    report = await _turn(loom, table, held, http=True, store=store)

    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert {put["document_id"] for put in loom.sent("put")} == {"row-2"}
    assert [request.url.raw_path for request in store.requests] == [b"/team-recordings/calls/b.pdf"]


async def test_a_manifest_turn_copies_each_object_the_server_asks_for(
    password: Path, key_file: Path
) -> None:
    """Fails when a turn reads an object the server did not ask for, uploads it other than
    under the claim with its format alone in the query, puts it without the upload's id
    or the row's description, counts it under the wrong media type, or reads an
    unchanged object again at the next turn."""
    # The walk lists the newest row first.
    table = Table(
        [
            _object_row("row-1", START_MS + 1, "calls/deck.PDF", _PDF),
            _object_row("row-2", START_MS, "calls/talk.mp3", _AUDIO, media_type="audio/mpeg"),
        ]
    )
    store = _store(("calls/deck.PDF", _PDF), ("calls/talk.mp3", _AUDIO))
    loom = _Held()
    loom.features = ["originals"]
    held = _manifest(password, key_file)

    report = await _turn(loom, table, held, http=True, store=store)

    assert (report.outcome, report.error) == ("done", "")
    counts = report.counts
    assert (counts["listed"], counts["uploaded"]) == (2, 2)
    assert (counts["objects_document"], counts["objects_audio"], counts["objects_video"]) == (
        1,
        1,
        0,
    )
    assert loom.uploaded == [_PDF, _AUDIO]
    uploads = loom.sent("upload")
    assert [upload["filename"] for upload in uploads] == ["original.pdf", "original.mp3"]
    assert {upload["claim"] for upload in uploads} == {"w1.1.claim"}
    probe, put, *_ = loom.sent("put")
    assert probe["payload_kind"] == put["payload_kind"] == "original"
    assert "upload_id" not in probe and put["upload_id"].endswith("-4000-8000-000000000000")
    assert (put["filename"], put["media_type"], put["size_bytes"]) == (
        "deck.PDF",
        "application/pdf",
        len(_PDF),
    )
    assert put["content_sha256"] == hashlib.sha256(_PDF).hexdigest()
    assert put["title"] == "Title of row-1" and "payload" not in put
    assert len(store.requests) == 2

    loom.full = True
    report = await _turn(loom, table, held, http=True, store=store)
    assert report.counts["unchanged"] == 2 and len(store.requests) == 2


async def test_nothing_a_manifest_turn_sends_loom_carries_the_bucket_credential(
    password: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a request a manifest turn sends Loom (a put, the upload's query, headers
    or bytes, a commit) or a line the turn logs carries the bucket credential's key id,
    secret or session token, as written or encoded for a query: Loom never holds the
    credential. Only the bucket's own requests carry the key id, in their signature, and
    the session token; none carries the secret."""
    token = "acme-session-token"
    key_file = credential(tmp_path / "objects.json", session_token=token)
    table = Table([_object_row("row-1", START_MS, "calls/deck.pdf", _PDF)])
    store = _store(("calls/deck.pdf", _PDF))
    loom = _Held()
    loom.features = ["originals"]
    caplog.set_level(logging.DEBUG)

    report = await _turn(loom, table, _manifest(password, key_file), http=True, store=store)

    assert (report.error, report.counts["uploaded"]) == ("", 1)
    paths = {request.url.path for request in loom.wire}
    assert {"/v1/knowledge.upload", "/v1/knowledge.source.worker.commit"} <= paths
    secrets = (KEY_ID, SECRET, token)
    forms = {form.encode() for secret in secrets for form in (secret, quote(secret, safe=""))}
    for request in loom.wire:
        headers = [b"%s: %s" % pair for pair in request.headers.raw]
        sent = b"\n".join([str(request.url).encode(), *headers, request.content])
        assert not any(form in sent for form in forms)
    assert len(store.requests) == 1
    for request in store.requests:
        assert ("Credential=" + KEY_ID + "/") in request.headers["authorization"]
        assert request.headers["x-amz-security-token"] == token
        assert SECRET not in str(request.headers)
    assert not any(secret in caplog.text for secret in secrets)


async def test_a_manifest_turn_reads_nothing_the_server_does_not_need(
    password: Path, key_file: Path
) -> None:
    """Fails when an object is read for a put the server answered without asking for
    its bytes, or any row of a manifest is sent to a server that takes no originals."""
    table = Table(
        [_object_row("row-1", START_MS, "calls/talk.mp3", _AUDIO, media_type="audio/mp4")]
    )
    store = _store(("calls/talk.mp3", _AUDIO))
    held = _manifest(password, key_file)
    for status in ("queued", "unchanged", "no_extractor", "extraction_failed"):
        loom = _Held()
        loom.features, loom.probe_status = ["originals"], status
        report = await _turn(loom, table, held, store=store)
        assert report.counts[status] == 1 and report.counts["objects_audio"] == 1
        assert loom.sent("upload") == [] and store.requests == []

    loom = _Held()
    report = await _turn(loom, table, held, store=store)
    assert report.counts["withheld_n1"] == 1 and report.counts["objects_audio"] == 0
    assert loom.sent("put") == [] and store.requests == []


@pytest.mark.parametrize("newest", ["current", "uncopied", "given_up"])
@pytest.mark.parametrize(
    ("refusal", "error", "passed"),
    [
        ("extractor", "internal", "failed"),
        ("signature", "reconnect_required", "object_refused"),
        ("time", "", "too_large"),
    ],
)
async def test_a_resumed_walk_passes_a_file_it_reaches_past_a_row_listed_again(
    password: Path, key_file: Path, refusal: str, error: str, passed: str, newest: str
) -> None:
    """Fails when a turn that resumes a walk ends at a file it gives up after its listing
    by change named the newest row again: that listing starts a minute before the newest
    row it named, so every turn would reach the file past that row alone and end there,
    and no row older than the file would ever be copied. The newest row is current, one
    the server copies nothing of, which each turn fetches again, or a file each turn gives
    up and passes, which must not count as the walk's pass. The file's upload finds no
    extractor, the bucket refuses its key's signature before serving any read, or only a
    turn's first instant leaves the time to carry it. The turn that fetched a row before
    the file and moved its checkpoint on ends there, and the next one passes it and copies
    the rows after it."""
    # A row a walk page, each older than the one before by more than the lookback, and
    # the rows whose files the turns give up.
    keys = {n: f"calls/Week {n} review.pdf" for n in range(1, 7)}
    given_up = [3, 6] if newest == "given_up" else [3]
    loom, store = _Held(), _store(*((key, _PDF) for key in keys.values()))
    loom.features = ["originals"]
    sizes = dict.fromkeys(keys, len(_PDF))
    if refusal == "extractor":
        loom.upload_answers = {f"row-{n}": "extractor_unavailable" for n in given_up}
    elif refusal == "signature":
        refused = httpx.Response(403, content=b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        store.instead.update({("team-recordings", keys[n]): refused for n in given_up})
    else:
        window = loom.turn_ends_in_s - COMMIT_RESERVE_S - ORIGINAL_RESERVE_S
        sizes.update(dict.fromkeys(given_up, window * ORIGINAL_MIN_BYTES_PER_S))
    rows = [
        _object_row(f"row-{n}", START_MS + n * 100_000, key, _PDF, size_bytes=sizes[n])
        for n, key in keys.items()
    ]
    # The rows the turn fetches before the file read nothing of the bucket.
    uncopied = ["row-4", *(["row-6"] if newest == "uncopied" else [])]
    loom.probe_answers = dict.fromkeys(uncopied, "no_extractor")
    copied = ["row-5", *(["row-6"] if newest == "current" else [])]
    table, held = Table(rows), _manifest(password, key_file, page_rows=2)
    # The walk's first page is read, and its second fails.
    table.instead[("walk", 2)] = httpx.Response(503)
    first = await _turn(loom, table, held, store=store)
    assert (first.error, sorted(loom.copies)) == ("upstream_unavailable", copied)

    resumed = await _turn(loom, table, held, store=store)

    assert (resumed.error, resumed.listing) == (error, "partial")
    assert resumed.counts["no_extractor"] == 1 and resumed.counts[passed] == 0
    assert json.loads(loom.checkpoint)["down"] == [START_MS + 400_000, "cm93LTQ="]

    again = await _turn(loom, table, held, store=store)

    assert again.error == "" and _cursors(table, "listing")[-1][1] == ""
    # The newest row is named again, and the file is passed, as is the newest row's when
    # it is given up too.
    named_again = {"current": "unchanged", "uncopied": "no_extractor"}.get(newest)
    assert named_again is None or again.counts[named_again] == 1
    assert again.counts[passed] == len(given_up)
    assert sorted(loom.copies) == ["row-1", "row-2", *copied]


@pytest.mark.parametrize(
    ("refusal", "error", "passed"),
    [
        ("extractor", "internal", "failed"),
        ("signature", "reconnect_required", "object_refused"),
        ("time", "", "too_large"),
    ],
)
async def test_a_resumed_walk_passes_a_file_at_a_page_head_while_rows_are_written(
    password: Path, key_file: Path, refusal: str, error: str, passed: str
) -> None:
    """Fails when a turn that resumes a walk ends at a file it gives up at the head of a
    walk page because its listing by change fetched a row written since the last turn:
    with a row written before every turn, every turn would end at the file, and no row
    older than it would ever be copied. The turn that fetched a row of the file's page
    before it ends there, and the next one, which fetches a newer row first, passes the
    file and copies the rows after it. The refusals are those of
    `test_a_resumed_walk_passes_a_file_it_reaches_past_a_row_listed_again`."""
    file_key = "calls/Week 3 review.pdf"
    loom, store, table = _Held(), _store(), Table()
    loom.features = ["originals"]

    def write(n: int) -> None:
        """Write row `n` and its object, older than row `n + 1` by more than the lookback."""
        store.put(f"calls/{n}.pdf", _PDF)
        table.rows.append(_object_row(f"row-{n}", START_MS + n * 100_000, f"calls/{n}.pdf", _PDF))

    size = len(_PDF)
    if refusal == "extractor":
        loom.upload_answers["row-3"] = "extractor_unavailable"
    elif refusal == "signature":
        refused = b"<Error><Code>SignatureDoesNotMatch</Code></Error>"
        store.instead["team-recordings", file_key] = httpx.Response(403, content=refused)
    else:
        window = loom.turn_ends_in_s - COMMIT_RESERVE_S - ORIGINAL_RESERVE_S
        size = window * ORIGINAL_MIN_BYTES_PER_S
    store.put(file_key, _PDF)
    table.rows.append(_object_row("row-3", START_MS + 300_000, file_key, _PDF, size_bytes=size))
    for n in (1, 2, 4, 5, 6):
        write(n)
    # The rows the turn fetches before the file read nothing of the bucket.
    loom.probe_answers = dict.fromkeys(["row-4", "row-7", "row-8"], "no_extractor")
    held = _manifest(password, key_file, page_rows=2)
    # The walk's first page is read, and its second fails.
    table.instead[("walk", 2)] = httpx.Response(503)
    first = await _turn(loom, table, held, store=store)
    assert (first.error, sorted(loom.copies)) == ("upstream_unavailable", ["row-5", "row-6"])

    write(7)
    resumed = await _turn(loom, table, held, store=store)

    assert (resumed.error, resumed.listing) == (error, "partial")
    assert resumed.counts["no_extractor"] == 2 and resumed.counts[passed] == 0
    assert json.loads(loom.checkpoint)["down"] == [START_MS + 400_000, "cm93LTQ="]

    write(8)
    again = await _turn(loom, table, held, store=store)

    assert again.error == ""
    assert (again.counts["no_extractor"], again.counts[passed]) == (2, 1)
    assert sorted(loom.copies) == ["row-1", "row-2", "row-5", "row-6"]
