"""The stored-link reads of a link check (`source_documents.uris_by_link`, `link_copies`)
bind their links a part that fits one value at a time, a statement each, so twenty of the
longest multi-byte links the op takes never pass a field's limit. The stream's rows keep
their order across the parts, a stream left early opens no later part, and a stream given
a source's suffix sends only that source's copies. The namespace's
read takes the request's label condition over the namespace's own rows: a row whose
removal lapsed for the caller is not read and takes no row of a link's bound, and no row
of the derived shadow is read."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import label_scope
from server.core.ch_params import FIELD_BYTES, rendered_width
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.domain.source_locate import ENTRY_MAX_CHARS, LOCATE_MAX_ENTRIES
from server.knowledge.store import source_documents
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_START = "https://example.com/"
# The longest links the op takes, of four-byte characters: about 160 KB in all.
LINKS = [
    _START + chr(0x1F600 + i) * (ENTRY_MAX_CHARS - len(_START)) for i in range(LOCATE_MAX_ENTRIES)
]
PER_LINK = 17


def fits(values: Sequence[str]) -> bool:
    """Whether `values` render to one list parameter within `FIELD_BYTES`."""
    return 2 + sum(rendered_width(v) for v in values) <= FIELD_BYTES


def test_the_links_bound_whole_would_pass_one_value() -> None:
    assert not fits(sorted(LINKS))


class _Client:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append(params)
        return [{"source_uri": f"doc:{len(link)}", "source_link": link} for link in params["links"]]


def test_uris_by_link_reads_the_links_a_fitting_part_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(source_documents, "get_client", lambda: client)
    found = asyncio.run(
        source_documents.uris_by_link("acme", "docs", [*LINKS, LINKS[0]], per_link=PER_LINK)
    )
    assert len(client.sent) > 1 and all(fits(p["links"]) for p in client.sent)
    assert [link for p in client.sent for link in p["links"]] == sorted(LINKS)
    # Each part's row bound counts its own links, so no link takes another's rows.
    assert all(p["n"] == len(p["links"]) * PER_LINK for p in client.sent)
    assert [link for _, link in found] == sorted(LINKS)


REMOVED = "secret#0:everyone"  # a removal entry whose rule lapsed for the caller


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_uris_by_link_reads_only_the_rows_the_callers_label_condition_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two documents store the link before the one the caller reads, each carrying a
    removal the caller does not hold, and the shadow holds a row of a label set the
    caller reads: a bound of one row a link reads the caller's document alone."""
    link = "https://example.com/page/1"

    def row(namespace: str, uri: str, removed: str = "", label_set: int = 0) -> str:
        reach = f"['{removed}']" if removed else "[]"
        return (
            f"('acme', '{namespace}', '{uri}', '', '{{\"source_link\": \"{link}\"}}', 1, "
            f"{reach}, {label_set})"
        )

    rows = [
        row("docs", "notion:a-hidden", REMOVED),
        row("docs", "notion:b-hidden", REMOVED),
        row("docs", "notion:c-open"),
        row(shadow_of("docs"), "notion:a-derived", label_set=7),
    ]
    local = LocalCH(
        "USE loom",
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, metadata, version, "
        "reach_removed, label_set_id) VALUES " + ", ".join(rows),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets, unheld={"docs": (REMOVED,)}, shadows={shadow_of("docs"): (7,)}
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(source_documents, "get_client", lambda: local)
    found = asyncio.run(source_documents.uris_by_link("acme", "docs", [link], per_link=1))
    assert found == [("notion:c-open", link)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_link_copies_sends_only_the_copies_under_the_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two sources' copies store the link: a stream given one source's suffix sends that
    source's copy alone, and one given none sends both."""
    link = "https://example.com/page/1"
    rows = ", ".join(
        f"('acme', 'mirror', '{uri}', '', '{{\"source_link\": \"{link}\"}}', 1)"
        for uri in ("gdrive:a#s1", "gdrive:b#s2")
    )
    local = LocalCH(
        "USE loom",
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, metadata, version) "
        "VALUES " + rows,
    )

    @asynccontextmanager
    async def candidates(sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        # The stream names its format; clickhouse-local appends its own.
        found = await local.query_all(sql.removesuffix(" FORMAT JSONEachRow"), params)

        async def stream() -> AsyncIterator[dict[str, Any]]:
            for row in found:
                yield row

        yield stream()

    monkeypatch.setattr(source_documents, "candidates", candidates)

    async def sent(suffix: str) -> list[str]:
        async with source_documents.link_copies("acme", "mirror", [link], suffix=suffix) as rows:
            return [str(r["source_uri"]) async for r in rows]

    assert asyncio.run(sent("#s1")) == ["gdrive:a#s1"]
    assert asyncio.run(sent("")) == ["gdrive:a#s1", "gdrive:b#s2"]


def _fake_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], list[int]]:
    """A stream statement per part that yields two copies a link; records each part's
    parameters and each part it closed."""
    sent: list[dict[str, Any]] = []
    closed: list[int] = []

    @asynccontextmanager
    async def candidates(sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        sent.append(params)

        async def rows() -> AsyncIterator[dict[str, Any]]:
            for link in params["links"]:
                for n in (1, 2):
                    yield {"namespace": "mirror", "source_uri": f"doc:{n}", "source_link": link}

        try:
            yield rows()
        finally:
            closed.append(len(sent))

    monkeypatch.setattr(source_documents, "candidates", candidates)
    return sent, closed


def test_link_copies_streams_each_part_in_link_order(monkeypatch: pytest.MonkeyPatch) -> None:
    sent, closed = _fake_stream(monkeypatch)

    async def run() -> list[tuple[str, str]]:
        async with source_documents.link_copies("acme", "mirror", LINKS) as stream:
            return [(r["source_link"], r["source_uri"]) async for r in stream]

    rows = asyncio.run(run())
    assert len(sent) > 1 and all(fits(p["links"]) for p in sent)
    assert rows == [(link, f"doc:{n}") for link in sorted(LINKS) for n in (1, 2)]
    assert closed == list(range(1, len(sent) + 1))


def test_a_stream_left_early_opens_no_later_part(monkeypatch: pytest.MonkeyPatch) -> None:
    sent, closed = _fake_stream(monkeypatch)

    async def run() -> None:
        async with source_documents.link_copies("acme", "mirror", LINKS) as stream:
            async for _row in stream:
                break

    asyncio.run(run())
    assert (len(sent), closed) == (1, [1])
