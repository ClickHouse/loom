"""A live operation whose `result` is `feed` reads an RSS 2.0 or Atom feed as one row per
entry, on the route and in its golden run: the same keys for either format, dates in UTC,
HTML read as Markdown text, a document type declaration refused before anything it
declares is read, a malformed feed or one that is no feed answered as any unreadable
answer is, and the operation's row and byte bounds kept. An operation that does not name
`feed` answers the feed's text as before."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from live_fakes import Live
from loom_source_worker import feed
from loom_source_worker.mapping import LiveOp, load
from loom_source_worker.mapping_read import result_value
from loom_source_worker.readers.http_mapped import HttpBinder
from loom_source_worker.readers.mapped import MappedOperation
from loom_source_worker.sync_types import ReaderError
from loom_source_worker.upstream_http import PinnedOrigin, Spacing
from mapped_fakes import HTTP_MAPPING, ORIGIN, Origin, ToolServer, tool, tool_call

_NO_PARAMETERS = {"type": "object", "properties": {}, "additionalProperties": False}
_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://example.com/media"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>Example status history</title>
    <link>https://status.example.com</link>
    <item>
      <title>Elevated error rate</title>
      <media:title>Not the title</media:title>
      <atom:link href="https://status.example.com/feed/101"/>
      <link>
        https://status.example.com/incidents/101
      </link>
      <guid isPermaLink="false">incident-101</guid>
      <pubDate>Sun, 01 Mar 2026 11:30:00 +0100</pubDate>
      <description><![CDATA[<p><small>Mar 1, 10:30 UTC</small><br><strong>Resolved</strong>
        - Errors are back to normal &amp; stay there.</p>]]></description>
    </item>
    <item>
      <title>Scheduled maintenance</title>
      <pubDate>not a date</pubDate>
    </item>
  </channel>
</rss>
"""
_ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example status history</title>
  <id>tag:status.example.com,2026:feed</id>
  <updated>2026-03-02T08:00:00Z</updated>
  <entry>
    <id>tag:status.example.com,2026:incident-102</id>
    <title type="html">Slow &lt;em&gt;search&lt;/em&gt; results</title>
    <link rel="self" href="https://status.example.com/feed/102"/>
    <link href="https://status.example.com/incidents/102"/>
    <published>2026-03-02T09:15:00+02:00</published>
    <updated>2026-03-02T07:45:30.250Z</updated>
    <source>
      <title>Another feed</title>
      <updated>2020-01-01T00:00:00Z</updated>
    </source>
    <content type="xhtml">
      <div xmlns="http://www.w3.org/1999/xhtml"><p>Search is slow.</p><p>A fix is out.</p></div>
    </content>
  </entry>
  <entry>
    <id>tag:status.example.com,2026:incident-103</id>
    <title>Login errors</title>
    <link rel="alternate" href="https://status.example.com/incidents/103"/>
    <published>Mon, 02 Mar 2026 12:00:00 GMT</published>
    <updated>yesterday</updated>
    <summary>Some sign-ins failed.</summary>
    <content type="html">&lt;p&gt;Not read: the summary comes first.&lt;/p&gt;</content>
  </entry>
</feed>
"""
_RSS_ENTRIES = [
    {
        "id": "incident-101",
        "title": "Elevated error rate",
        "link": "https://status.example.com/incidents/101",
        "published": "2026-03-01T10:30:00Z",
        "updated": None,
        "summary": "Mar 1, 10:30 UTC\nResolved - Errors are back to normal & stay there.",
    },
    {
        "id": None,
        "title": "Scheduled maintenance",
        "link": None,
        "published": None,
        "updated": None,
        "summary": None,
    },
]
# The columns a feed operation declares, one for each key of an entry.
_COLUMNS = [
    {"name": "id", "path": "$.id"},
    {"name": "title", "path": "$.title"},
    {"name": "link", "path": "$.link"},
    {"name": "published", "path": "$.published", "type": "datetime"},
    {"name": "updated", "path": "$.updated", "type": "datetime"},
    {"name": "summary", "path": "$.summary"},
]


def _items(count: int, summary: str = "") -> str:
    """An RSS feed of `count` items, each with `summary` as its description."""
    items = "".join(
        f"<item><guid>n{n}</guid><title>Item {n}</title><description>{summary}</description></item>"
        for n in range(count)
    )
    return f"<rss version='2.0'><channel><title>Example</title>{items}</channel></rss>"


def _feed_op(name: str = "incidents", **keys: Any) -> dict[str, Any]:
    """An operation that reads the feed at `/history.rss` as one row an entry."""
    op: dict[str, Any] = {
        "name": name,
        "description": "The incidents of the status history feed, the newest first.",
        "kind": "query",
        "call": {"path": ["history.rss"]},
        "parameters": _NO_PARAMETERS,
        "golden": {},
        "result": "feed",
        "columns": _COLUMNS,
    }
    return op | keys


def _served(body: str, content_type: str = "application/rss+xml") -> Origin:
    return Origin(
        lambda request: httpx.Response(200, text=body, headers={"content-type": content_type})
    )


def test_an_rss_feed_reads_one_entry_per_item() -> None:
    """An item's own `<link>`, not an `atom:link` before it, and its own `<title>`, not
    `media:title`: an element of another namespace fills no key."""
    assert feed.entries(_RSS) == _RSS_ENTRIES


def test_an_atom_feed_reads_one_entry_per_entry() -> None:
    """An entry's own link, not its `self` one; its source feed's title and date fill
    nothing; its summary before its content, and its content when it has none."""
    assert feed.entries(_ATOM) == [
        {
            "id": "tag:status.example.com,2026:incident-102",
            "title": "Slow search results",
            "link": "https://status.example.com/incidents/102",
            "published": "2026-03-02T07:15:00Z",
            "updated": "2026-03-02T07:45:30.250000Z",
            "summary": "Search is slow.\n\nA fix is out.",
        },
        {
            "id": "tag:status.example.com,2026:incident-103",
            "title": "Login errors",
            "link": "https://status.example.com/incidents/103",
            "published": "2026-03-02T12:00:00Z",
            "updated": None,
            "summary": "Some sign-ins failed.",
        },
    ]


@pytest.mark.parametrize(
    ("written", "utc"),
    [
        ("Sun, 01 Mar 2026 10:00:00 GMT", "2026-03-01T10:00:00Z"),
        ("Sun, 01 Mar 2026 10:00:00 -0500", "2026-03-01T15:00:00Z"),
        ("1 Mar 2026 10:00 EST", "2026-03-01T15:00:00Z"),
        ("Sun, 01 Mar 2026 10:00:00 -0000", "2026-03-01T10:00:00Z"),
        ("2026-03-01T10:00:00Z", "2026-03-01T10:00:00Z"),
        ("2026-03-01T12:00:00.5+02:00", "2026-03-01T10:00:00.500000Z"),
        ("2026-03-01T10:00:00", "2026-03-01T10:00:00Z"),
        ("not a date", None),
        ("Sun, 32 Mar 2026 10:00:00 GMT", None),
        ("0001-01-01T00:00:00+01:00", None),
    ],
)
def test_a_date_of_either_format_reads_in_utc_and_any_other_is_null(
    written: str, utc: str | None
) -> None:
    assert feed.utc_text(written) == utc


@pytest.mark.parametrize(
    "document",
    [
        # Entities that expand to one another, each ten times the one before.
        '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">'
        "]><rss><channel><item><title>&c;</title></item></channel></rss>",
        '<!DOCTYPE rss [<!ENTITY file SYSTEM "file:///etc/hostname">]>'
        "<rss><channel><item><title>&file;</title></item></channel></rss>",
        '<!DOCTYPE rss SYSTEM "https://status.example.com/rss.dtd"><rss><channel/></rss>',
        "<!DOCTYPE feed><feed xmlns='http://www.w3.org/2005/Atom'/>",
    ],
    ids=["expanding-entities", "external-entity", "external-dtd", "bare-doctype"],
)
def test_a_document_type_declaration_is_refused(document: str) -> None:
    with pytest.raises(ReaderError) as refused:
        feed.entries(document)
    assert refused.value.code == "protocol"


@pytest.mark.parametrize(
    "document",
    [
        "",
        "not xml",
        '{"items": []}',
        "<rss><channel><item><title>open</channel></rss>",
        "<rss><channel><item><title>&nbsp;</title></item></channel></rss>",
        "<rss><channel/></rss><rss/>",
        "<html><body><p>A page</p></body></html>",
        "<feed><entry><title>No Atom namespace</title></entry></feed>",
    ],
    ids=[
        "empty",
        "text",
        "json",
        "unclosed",
        "undeclared-entity",
        "second-root",
        "html",
        "foreign-feed",
    ],
)
def test_a_malformed_document_or_one_that_is_no_feed_is_refused(document: str) -> None:
    with pytest.raises(ReaderError) as refused:
        feed.entries(document)
    assert refused.value.code == "protocol"


def test_reading_stops_at_the_entry_past_the_bound() -> None:
    """A feed with more entries than any operation answers rows yields one past that
    bound, so it reads `truncated`, and reads nothing after: not even a tail that is
    no XML."""
    max_rows = LiveOp.model_fields["max_rows"].metadata
    assert feed.MAX_ENTRIES == 1 + next(bound.le for bound in max_rows if hasattr(bound, "le"))
    document = _items(feed.MAX_ENTRIES + 500).replace("</channel></rss>", "<broken")
    read = feed.entries(document)
    assert len(read) == feed.MAX_ENTRIES
    assert read[-1]["id"] == f"n{feed.MAX_ENTRIES - 1}"


def test_a_feed_result_is_read_from_one_text_and_takes_no_result_path() -> None:
    op = LiveOp.model_validate_json(json.dumps(_feed_op()))
    assert op.call.result == "text"  # type: ignore[union-attr]
    assert result_value(None, [_RSS], "feed") == _RSS_ENTRIES
    with pytest.raises(ReaderError):
        result_value(None, [_RSS, _RSS], "feed")
    with pytest.raises(ValueError, match="a feed result has no paths"):
        LiveOp.model_validate_json(json.dumps(_feed_op(result_path="$.items")))
    as_json = {"path": ["history.rss"], "result": "json"}
    with pytest.raises(ValueError, match="an HTTP request's result is text"):
        LiveOp.model_validate_json(json.dumps(_feed_op(call=as_json)))


@pytest.mark.parametrize(
    ("body", "content_type"),
    [(_RSS, "application/rss+xml"), (_ATOM, "text/xml; charset=utf-8")],
    ids=["rss", "atom"],
)
async def test_a_feed_operation_answers_one_row_per_entry(body: str, content_type: str) -> None:
    origin = _served(body, content_type)
    live = Live(origin, [_feed_op()])
    status, answer = await live.call("incidents", {})
    assert (status, answer["status"], answer["truncated"]) == (200, "ok", False)
    assert answer["columns"] == [
        {"name": column["name"], "type": column.get("type", "string")} for column in _COLUMNS
    ]
    names = [column["name"] for column in _COLUMNS]
    assert answer["rows"] == [[entry[name] for name in names] for entry in feed.entries(body)]
    (request,) = origin.requests
    assert request.url.path == "/history.rss"


async def test_a_golden_run_reads_a_feed_as_its_entries() -> None:
    """The run a golden check makes reads the feed through the reading the route uses,
    with the request reading text."""
    site = _served(_RSS)
    mapping = load(json.dumps({**HTTP_MAPPING, "live_ops": [_feed_op()]}).encode())
    origin = PinnedOrigin(ORIGIN, site, site.resolve, site.sleep)
    operation = MappedOperation(
        mapping.live_ops[0],
        mapping,
        lambda upstream: HttpBinder(mapping, origin, token=None),
        spacing=Spacing(),
    )
    deadline = asyncio.get_running_loop().time() + 30
    value = await operation.run({}, upstream=None, deadline=deadline)
    assert value == _RSS_ENTRIES
    (request,) = site.requests
    assert (request.url.path, request.headers["accept"]) == ("/history.rss", "text/*")


async def test_a_tool_whose_one_text_is_a_feed_answers_one_row_per_entry() -> None:
    def answer(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": _RSS}]}

    server = ToolServer([tool("history")], answer)
    op = _feed_op(call=tool_call("history"))
    status, reply = await Live(server, [op]).call("incidents", {})
    assert (status, reply["status"], len(reply["rows"])) == (200, "ok", 2)
    assert reply["rows"][0][:2] == ["incident-101", "Elevated error rate"]


async def test_a_feed_keeps_the_operations_row_and_byte_bounds() -> None:
    rows = _feed_op(max_rows=3, columns=_COLUMNS[:2])
    _, answer = await Live(_served(_items(10)), [rows]).call("incidents", {})
    assert (answer["status"], answer["truncated"]) == ("ok", True)
    assert answer["rows"] == [["n0", "Item 0"], ["n1", "Item 1"], ["n2", "Item 2"]]

    larger = _items(40, "x" * 100)
    assert len(larger) > 2048
    _, answer = await Live(_served(larger), [_feed_op(max_result_bytes=2048)]).call("incidents", {})
    assert (answer["status"], answer["reason"], answer["rows"]) == ("cut_off", "bytes", [])

    # The feed fits the bound, and three columns that each read an item's one long
    # summary do not: the rows are dropped from the end to fit the reply.
    wide = [{"name": name, "path": "$.summary"} for name in ("a", "b", "c")]
    fitted = _feed_op(max_result_bytes=4096, columns=[*_COLUMNS[:1], *wide])
    body = _items(20, "r" * 90)
    assert len(body) < 4096
    live = Live(_served(body), [fitted])
    request = b'{"params":{}}'
    reply = await live.post(live.grant("incidents", request), request)
    answer = reply.json()
    assert (answer["status"], answer["truncated"]) == ("ok", True)
    assert 0 < len(answer["rows"]) < 20 and len(reply.content) <= 4096
    assert [row[0] for row in answer["rows"]] == [f"n{n}" for n in range(len(answer["rows"]))]


@pytest.mark.parametrize(
    "body",
    [
        "<rss><channel><item><title>open</channel></rss>",
        '<!DOCTYPE rss [<!ENTITY a "a">]>'
        "<rss><channel><item><title>&a;</title></item></channel></rss>",
        "<html><body>Moved</body></html>",
        '{"incidents": []}',
    ],
    ids=["malformed", "doctype", "html", "json"],
)
async def test_a_feed_that_cannot_be_read_answers_upstream_error(body: str) -> None:
    _, answer = await Live(_served(body), [_feed_op()]).call("incidents", {})
    assert (answer["status"], answer["reason"], answer["rows"]) == (
        "unavailable",
        "upstream_error",
        [],
    )


async def test_an_operation_that_does_not_read_a_feed_answers_its_text_in_one_cell() -> None:
    """Without `result: feed` the feed's answer is as it was: one row whose one `json`
    cell holds the whole text."""
    text_op = _feed_op(result="text", columns=[])
    _, answer = await Live(_served(_RSS), [text_op]).call("incidents", {})
    assert answer["status"] == "ok"
    assert answer["columns"] == [{"name": "value", "type": "json"}]
    assert answer["rows"] == [[json.dumps(_RSS, ensure_ascii=False, separators=(",", ":"))]]
