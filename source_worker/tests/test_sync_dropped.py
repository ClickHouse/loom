"""A turn sums what the HTML conversion of its documents left out: each commit once a
document dropped an element carries the turn's total so far as `dropped_elements`, and a
turn whose documents dropped nothing sends none."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path

import jsonschema
from loom_source_worker.readers.sitemap import SitemapSite
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from site_fakes import Site, index, page, profile, urlset
from turn_fakes import Loom

_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = _WIRE["knowledge.source.worker.commit"]["input"]


def _site(first: str, second: str) -> Site:
    """An origin of two pages whose `<main>` holds `first` and `second`, each in a
    sitemap file of its own, so the turn commits after each."""
    return Site(
        {
            "/sitemap.xml": index("/one.xml", "/two.xml"),
            "/one.xml": urlset("/a"),
            "/two.xml": urlset("/b"),
            "/a": page("A", first),
            "/b": page("B", second),
        }
    )


async def _turn(loom: Loom, site: Site) -> TurnReport:
    held = profile()
    backend = ServiceBackend(
        [held],
        {"sitemap": partial(SitemapSite, transport=site, resolve=site.resolve, sleep=site.sleep)},
    )
    loom.digest = held.digest
    return await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )


async def test_two_documents_drops_sum_into_the_turns_commits() -> None:
    """Fails when a document's dropped elements do not reach the commit after it, when a
    later commit carries less than the turn's total so far, or when the field is one the
    commit op does not declare."""
    site = _site(
        "<p>One.</p><script>track()</script><img src='/one.png'>",
        "<p>Two.</p><img src='/two.png'><iframe src='/frame'></iframe>"
        "<table><tr><td>cell<table><tr><td>inner</td></tr></table></td></tr></table>",
    )
    loom = Loom(reader="sitemap")
    assert (await _turn(loom, site)).outcome == "done"
    assert [put["document_id"] for put in loom.sent("put")] == ["/a", "/b"]
    both = {"script": 1, "img": 2, "iframe": 1, "table_in_cell": 1}
    commits = loom.sent("commit")
    assert [commit.get("dropped_elements") for commit in commits] == [
        {"script": 1, "img": 1},
        both,
        both,
    ]
    assert "dropped_elements" in _COMMIT["properties"]
    validator = jsonschema.Draft202012Validator(_COMMIT)
    for commit in commits:
        validator.validate({**commit, "org": "acme"})


async def test_a_turn_that_dropped_nothing_sends_no_field() -> None:
    """Fails when a turn whose documents left nothing out sends `dropped_elements`,
    which a server one build behind would name ignored on every commit. The navigation
    outside the page's `<main>` is not what the text left out."""
    loom = Loom(reader="sitemap")
    assert (await _turn(loom, _site("<p>One.</p>", "<p>Two.</p>"))).outcome == "done"
    commits = loom.sent("commit")
    assert len(commits) == 3
    assert not any("dropped_elements" in commit for commit in commits)
