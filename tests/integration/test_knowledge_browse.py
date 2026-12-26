"""Browsing documents as files against a running server and its ClickHouse:
`knowledge.list` with `delimiter` lists one folder, its documents and its subfolders with
their counts, pages it by its own cursor and refuses `order`; `knowledge.get` with
`lines` reads a range of lines and the text's line count."""

from __future__ import annotations

from typing import Any

import httpx

from tests.integration._resources import past_rate_limit, unique_org

NS = "team"
TREE = (
    "docs/adr/0001.md",
    "docs/adr/0002.md",
    "docs/adr/drafts/a.md",
    "docs/adr/drafts/b.md",
    "docs/adr0.md",
    "docs/other.md",
)


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    """The answer to `op`, sent again after a rate limit: these tests are about what a
    read answers, not the pace of the calls."""
    return await past_rate_limit(
        lambda: c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})
    )


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await _post(c, op, org, **body)
    assert r.status_code == 200, r.text
    answer = dict(r.json())
    assert "ignored_args" not in answer, answer["ignored_args"]
    return answer


async def _write_tree(c: httpx.AsyncClient, org: str) -> None:
    for uri in TREE:
        await _op(c, "knowledge.add", org, source_uri=uri, title=uri, content=f"The text of {uri}.")


def _prefixes(page: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(p["namespace"], p["prefix"], p["documents"]) for p in page["prefixes"]]


def _uris(page: dict[str, Any]) -> list[str]:
    return [row["source_uri"] for row in page["rows"]]


async def test_a_folder_lists_its_documents_and_subfolders(control_plane_url: str) -> None:
    """The folder `docs/adr/` of six documents holds two documents and the subfolder
    `docs/adr/drafts/` of two; each row is the row `knowledge.list` serves of it without
    `delimiter`. Fails when the listing descends into the subfolder, counts a document
    outside it, or builds its rows apart from the list's own."""
    org = unique_org("browse-folder")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write_tree(c, org)
        folder = await _op(c, "knowledge.list", org, uri_prefix=["docs/adr/"], delimiter="/")
        assert _uris(folder) == ["docs/adr/0001.md", "docs/adr/0002.md"]
        assert _prefixes(folder) == [(NS, "docs/adr/drafts/", 2)]
        assert folder["next_cursor"] is None

        flat = await _op(c, "knowledge.list", org, uri_prefix=["docs/adr/"])
        own = {row["source_uri"]: row for row in flat["rows"]}
        assert [own[row["source_uri"]] for row in folder["rows"]] == folder["rows"]

        top = await _op(c, "knowledge.list", org, delimiter="/")
        assert (_uris(top), _prefixes(top)) == ([], [(NS, "docs/", 6)])


async def test_a_folder_listing_with_order_recent_is_refused(control_plane_url: str) -> None:
    """`order: "recent"` with `delimiter` is a 422 `filter_combination` naming both
    fields, and so are two prefixes: a folder is listed in path order, one at a time.
    Fails when the server lists by date instead or picks one of the prefixes."""
    org = unique_org("browse-refused")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        for body, fields in (
            ({"order": "recent"}, ["delimiter", "order"]),
            ({"uri_prefix": ["docs/", "notes/"]}, ["delimiter", "uri_prefix"]),
        ):
            r = await _post(c, "knowledge.list", org, delimiter="/", **body)
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["reason"] == "filter_combination", detail
            assert sorted(detail["fields"]) == fields, detail


async def test_a_folder_pages_with_its_cursor(control_plane_url: str) -> None:
    """`docs/` read one entry a page lists `docs/adr/` (four documents), `docs/adr0.md`
    and `docs/other.md` once each, in path order. The cursor after `docs/adr/` skips its
    subtree and does not list `docs/adr0.md` twice; a cursor of a list by time is
    refused. Fails when a page boundary drops or repeats an entry."""
    org = unique_org("browse-pages")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write_tree(c, org)
        entries: list[tuple[str, Any]] = []
        cursor = None
        for _ in range(10):
            page = await _op(
                c,
                "knowledge.list",
                org,
                uri_prefix=["docs/"],
                delimiter="/",
                limit=1,
                **({"cursor": cursor} if cursor else {}),
            )
            assert len(page["rows"]) + len(page["prefixes"]) <= 1, page
            entries += [("prefix", p) for p in _prefixes(page)]
            entries += [("row", uri) for uri in _uris(page)]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert entries == [
            ("prefix", (NS, "docs/adr/", 4)),
            ("row", "docs/adr0.md"),
            ("row", "docs/other.md"),
        ]

        by_time = await _op(c, "knowledge.list", org, limit=1)
        assert by_time["next_cursor"]
        r = await _post(
            c, "knowledge.list", org, delimiter="/", limit=1, cursor=by_time["next_cursor"]
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "CURSOR_ORDER_CHANGED", r.text


async def test_a_scheme_address_is_listed_under_its_first_folder(control_plane_url: str) -> None:
    """The top lists `doc://kb/policy.md` under `doc://kb/`, a prefix that ends inside
    `doc://` lists the same entries, and `doc://kb/` holds the document and its
    subfolder; read one entry a page, the top's entries are those of one page. Fails
    when a '/' of `doc://` ends a folder, so the top answers `doc:/`, or when a page
    boundary passes an entry."""
    org = unique_org("browse-scheme")
    uris = ("doc://kb/policy.md", "doc://kb/hr/leave.md", "doc://ops/x.md", "docs/a.md")
    expected = [(NS, "doc://kb/", 2), (NS, "doc://ops/", 1), (NS, "docs/", 1)]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        for uri in uris:
            await _op(
                c, "knowledge.add", org, source_uri=uri, title=uri, content=f"The text of {uri}."
            )
        top = await _op(c, "knowledge.list", org, delimiter="/")
        assert (_uris(top), _prefixes(top)) == ([], expected)
        for prefix in ("doc:", "doc:/", "doc://"):
            under = await _op(c, "knowledge.list", org, uri_prefix=[prefix], delimiter="/")
            assert (_uris(under), _prefixes(under)) == ([], expected[:2]), prefix
        folder = await _op(c, "knowledge.list", org, uri_prefix=["doc://kb/"], delimiter="/")
        assert _uris(folder) == ["doc://kb/policy.md"]
        assert _prefixes(folder) == [(NS, "doc://kb/hr/", 1)]

        paged: list[tuple[str, str, int]] = []
        cursor = None
        for _ in range(10):
            page = await _op(
                c,
                "knowledge.list",
                org,
                delimiter="/",
                limit=1,
                **({"cursor": cursor} if cursor else {}),
            )
            paged += _prefixes(page)
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert paged == expected


async def test_get_lines_reads_a_range_and_the_line_count(control_plane_url: str) -> None:
    """Lines 2-3 of a five-line text with carriage returns are its second and third
    lines without them, with `line_count` 5 as on the whole read, and a `range` naming
    where they lie in the text; `revision` and `content_sha256` stay the whole text's.
    At the document's one revision the text is the exact past answer, read by lines as
    today's. Fails when a range keeps a carriage return, counts a trailing line feed as
    a line, answers a hash of the range, or refuses a range of a past text."""
    org = unique_org("browse-lines")
    text = "# Runbook\r\nStep one.\r\nStep two.\r\n\r\nDone.\r\n"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _op(c, "knowledge.add", org, source_uri="runbook.md", content=text)
        whole = await _op(c, "knowledge.get", org, source_uri="runbook.md")
        assert (whole["line_count"], whole["body_total"], whole["complete"]) == (5, 42, True)
        part = await _op(
            c, "knowledge.get", org, source_uri="runbook.md", lines={"start": 2, "end": 3}
        )
        assert (part["content"], part["line_count"]) == ("Step one.\nStep two.", 5)
        assert part["range"] == {"char_start": 11, "char_end": 33, "line_start": 2, "line_end": 3}
        assert (part["complete"], part["evidence"]) == (False, "partial")
        same = ("revision", "content_sha256", "title", "doc_id")
        assert {k: part[k] for k in same} == {k: whole[k] for k in same}

        r = await _post(
            c, "knowledge.get", org, source_uri="runbook.md", lines={"start": 3, "end": 2}
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["reason"] == "bad_lines", r.text
        past = await _op(
            c,
            "knowledge.get",
            org,
            source_uri="runbook.md",
            revision=1,
            lines={"start": 1, "end": 2},
        )
        assert (past["as_recorded"], past["content"]) == ("exact", "# Runbook\nStep one.")
        assert past["range"] == {"char_start": 0, "char_end": 22, "line_start": 1, "line_end": 2}


async def test_get_lines_past_the_end(control_plane_url: str) -> None:
    """A range that ends past the last line stops there; one that starts past it answers
    an empty text, still found, with the line count. Fails when either is refused."""
    org = unique_org("browse-lines-end")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _op(c, "knowledge.add", org, source_uri="short.md", content="one\ntwo\nthree")
        tail = await _op(
            c, "knowledge.get", org, source_uri="short.md", lines={"start": 2, "end": 2000}
        )
        assert (tail["content"], tail["line_count"]) == ("two\nthree", 3)
        past = await _op(
            c, "knowledge.get", org, source_uri="short.md", lines={"start": 4, "end": 9}
        )
        assert (past["found"], past["content"], past["line_count"]) == (True, "", 3)


async def test_get_lines_serves_a_range_of_any_length(control_plane_url: str) -> None:
    """A range of 10,000 lines is served whole to a call with no reply budget. Fails
    when a long range is refused."""
    org = unique_org("browse-lines-long")
    text = "".join(f"line {n}\n" for n in range(1, 10_501))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _op(c, "knowledge.add", org, source_uri="long.md", content=text)
        part = await _op(
            c, "knowledge.get", org, source_uri="long.md", lines={"start": 2, "end": 10_001}
        )
        assert part["content"] == "\n".join(f"line {n}" for n in range(2, 10_002))
        assert (part["line_count"], part["truncated"], part.get("cut")) == (10_500, False, None)
        assert (part["range"]["line_start"], part["range"]["line_end"]) == (2, 10_001)
