"""A source assigned to a worker unfurls the links of its items to the hosts its admin
listed: the pages are quoted after each item's text, against ClickHouse and a running
server whose LOOM_KNOWLEDGE_UNFURL_PRIVATE_HOSTS lists 127.0.0.1, where the
`unfurl_host` fixture serves them. The worker package's loop uploads the items through
the HTTP ops, as `test_service_worker_turn` runs it.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import DOCUMENT_TURNS, HttpLoom
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import PUT_BATCH

from tests.fixtures import unfurl_host
from tests.integration._resources import unique_org
from tests.integration.test_service_worker_turn import _Site, _until_idle
from tests.integration.test_source_worker_turn_ch import HOST, _post

SERVICE = "sa:docs-sync"
DOCS = "team-docs"
NAME = "ferry-notes"


@pytest.fixture
def host() -> Iterator[unfurl_host.UnfurlHost]:
    with unfurl_host.serve() as served:
        yield served


class _SinglePuts(HttpLoom):
    """Run the worker against the same server using its single-document upload op."""

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        answer = await super().claim(readers, digests, kinds)
        # The worker chooses put when the claim does not advertise put_batch.
        answer["server_features"] = [f for f in answer.get("server_features", []) if f != PUT_BATCH]
        return answer


class _Resent(_Site):
    """A site whose pages' revisions move on at each `again` while their text stays, so
    the worker puts each page again with the text its copy holds."""

    def __init__(self, profile: Profile) -> None:
        super().__init__(profile)
        self.turn = 0

    def _revision(self, page: str) -> str:
        return f"{super()._revision(page)}.{self.turn}"


@dataclass(frozen=True)
class _Synced:
    # A reader's `knowledge.get` of a page's copy, by the page's id.
    get: Callable[[str], dict[str, Any]]
    # The text of each chunk of `source_class` a reader's search for `query` finds.
    found: Callable[[str, str], list[str]]
    # A full turn that puts every page again, at a new revision with the same text.
    again: Callable[[], Awaitable[None]]


async def _synced(
    base: str,
    mint_test_token: Any,
    org: str,
    pages: dict[str, str],
    tmp_path: Path,
    *,
    unfurl: dict[str, Any],
    batch: bool = True,
) -> _Synced:
    """`pages` assigned as a worker's source of `org`, its unfurl option set to `unfurl`
    by a namespace admin, and synced once."""
    profile = parse_profile(json.dumps({"reader": "pages", "pages": pages}).encode())
    built: list[_Resent] = []

    def site(held: Profile) -> _Resent:
        built.append(_Resent(held))
        return built[-1]

    backend = ServiceBackend([profile], {"pages": site})
    # A person: only one declares that the upstream restricts no item to some readers.
    admin = mint_test_token(
        org=org, namespaces=[DOCS], roles=["admin"], subject=HOST, is_service_account=False
    )
    made = _post(
        base,
        admin,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "pages",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": "site"}],
            "upstream_rights": "none",
        },
    )
    assert made.status_code == 200, made.text[:300]
    set_ = _post(
        base,
        admin,
        "knowledge.source.update",
        {"org": org, "namespace": DOCS, "name": NAME, "unfurl": unfurl},
    )
    assert set_.status_code == 200, set_.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)

    async def turn() -> None:
        client = HttpLoom if batch else _SinglePuts
        loom = client(origin=base, org=org, token=partial(read_token, token))
        try:
            await _until_idle(loom, backend)
        finally:
            await loom.aclose()

    await turn()
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def search(query: str, **narrowed: Any) -> list[dict[str, Any]]:
        # The item and both quotes can share one heading. Only the item names its source.
        asked = {
            "org": org,
            "namespace": DOCS,
            "query": query,
            "top_k": 10,
            "collapse_sections": False,
            **narrowed,
        }
        found = _post(base, reader, "knowledge.search", asked)
        assert found.status_code == 200, found.text[:300]
        return list(found.json()["results"])

    def get(page: str) -> dict[str, Any]:
        (uri,) = {
            hit["source_uri"]
            for hit in search(page)
            if (hit.get("synced_from") or {}).get("document_id") == page
        }
        got = _post(
            base, reader, "knowledge.get", {"org": org, "namespace": DOCS, "source_uri": uri}
        )
        assert got.status_code == 200, got.text[:300]
        return dict(got.json())

    def found(query: str, source_class: str) -> list[str]:
        hits = search(query, source_classes=[source_class])
        assert all(hit["source_class"] == source_class for hit in hits), hits
        return [hit["content"] for hit in hits]

    async def again() -> None:
        for held in built:
            held.turn += 1
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(
            base,
            writer,
            "knowledge.source.sync_now",
            {"org": org, "namespace": DOCS, "name": NAME, "full": True},
        )
        assert asked.status_code == 200, asked.text[:300]
        await turn()

    return _Synced(get, found, again)


def _item(title: str, *links: str) -> str:
    return f"# {title}\n\nThe {title.lower()} page links " + ", ".join(links) + "."


async def test_two_allowlisted_links_become_quoted_sections_and_a_third_is_counted(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """Fails when an item's links to the listed host are not quoted after its text, each
    under its URL and time, when `unfurled` does not name them, when the chunks of a
    quoted page are not stored as external text and the item's as its own class, or when
    the link past the per-item limit is requested or not counted."""
    org = worker_source_org(unique_org("unfurl-quoted"))
    links = [host.url("/text"), host.url("/doc"), host.url("/html")]
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": _item("Ferry", *links)},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"], "per_item": 2},
    )
    doc = synced.get("ferry")
    sections = doc["unfurled"]["sections"]
    assert [s["url"] for s in sections] == links[:2]
    assert doc["unfurled"]["skipped"] == {"over_limit": 1}
    content = doc["content"]
    for s in sections:
        block = content[s["range"]["start"] : s["range"]["end"]]
        assert block.startswith(f"> Unfurled from {s['url']} at ")
    assert unfurl_host.TEXT in content and unfurl_host.DOC in content
    external = synced.found(unfurl_host.TEXT, "external")
    assert any(unfurl_host.TEXT in text for text in external), external
    assert any(unfurl_host.DOC in text for text in external), external
    imported = synced.found("The ferry page links", "imported")
    assert any("The ferry page links" in text for text in imported), imported
    assert not any(unfurl_host.TEXT in text or unfurl_host.DOC in text for text in imported)
    assert "/html" not in host.requests


async def test_a_capability_url_and_an_unlisted_host_are_never_requested(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """Fails when a link whose fragment may carry a key, or a link to a host the source
    does not list, is requested, or when either is not counted."""
    org = worker_source_org(unique_org("unfurl-skipped"))
    keyed = host.url("/doc#key=abc123")
    unlisted = host.url("/text").replace("127.0.0.1", "localhost")
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": _item("Ferry", keyed, unlisted)},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"]},
    )
    doc = synced.get("ferry")
    assert doc["unfurled"] == {
        "sections": [],
        "skipped": {"capability_url": 1, "not_allowlisted": 1},
    }
    assert host.requests == []


async def test_a_link_in_a_hidden_passage_is_never_requested(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """Fails when a link inside a comment, which the write's screen leaves out of every
    read, is requested or counted, or when the quoted page's range does not cover its
    block in the text served without the comment."""
    org = worker_source_org(unique_org("unfurl-hidden"))
    item = (
        f"# Ferry\n\n<!-- draft: {host.url('/doc')} -->\n\n"
        f"The ferry page links {host.url('/text')}."
    )
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": item},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"]},
    )
    doc = synced.get("ferry")
    assert host.requests == ["/text"]
    (section,) = doc["unfurled"]["sections"]
    assert section["url"] == host.url("/text")
    assert not doc["unfurled"].get("skipped")
    content = doc["content"]
    assert host.url("/doc") not in content
    block = content[section["range"]["start"] : section["range"]["end"]]
    assert block.startswith(f"> Unfurled from {host.url('/text')} at ")


async def test_a_redirect_and_a_slow_page_fail_without_failing_the_item(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """Fails when a redirect is followed, when a page slower than the timeout fails the
    item's write, or when either is not counted failed beside the quoted page."""
    org = worker_source_org(unique_org("unfurl-failed"))
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": _item("Ferry", host.url("/redirect"), host.url("/slow"), host.url("/text"))},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"], "per_item": 3, "timeout_s": 2},
    )
    doc = synced.get("ferry")
    assert [s["url"] for s in doc["unfurled"]["sections"]] == [host.url("/text")]
    assert doc["unfurled"]["skipped"] == {"failed": 2}
    assert host.requests.count("/text") == 1  # the redirect's target was not followed


async def test_a_secret_in_a_fetched_page_is_screened(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """Fails when a credential-shaped value of a quoted page is stored as read, or when
    the section's range no longer covers its block once the screen changed the text."""
    org = worker_source_org(unique_org("unfurl-secret"))
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": _item("Ferry", host.url("/secret"))},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"]},
    )
    doc = synced.get("ferry")
    content = doc["content"]
    assert unfurl_host.SECRET not in content
    (section,) = doc["unfurled"]["sections"]
    block = content[section["range"]["start"] : section["range"]["end"]]
    assert block.startswith(f"> Unfurled from {host.url('/secret')} at ")
    assert block.rstrip().endswith("from the vault.")


@pytest.mark.parametrize("batch", [False, True], ids=["put", "put_batch"])
async def test_a_new_revision_of_the_same_text_keeps_or_refreshes_the_quote(
    batch: bool,
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    host: unfurl_host.UnfurlHost,
    tmp_path: Path,
) -> None:
    """A single put keeps the chunk and its quote. A batch rewrites the document and
    fetches the page once more. Both must store the new revision and serve the quote."""
    org = worker_source_org(unique_org("unfurl-unchanged"))
    synced = await _synced(
        control_plane_url,
        mint_test_token,
        org,
        {"ferry": _item("Ferry", host.url("/text"))},
        tmp_path,
        unfurl={"hosts": ["127.0.0.1"]},
        batch=batch,
    )
    before = synced.get("ferry")
    assert host.requests == ["/text"]
    await synced.again()
    after = synced.get("ferry")
    assert after["metadata"]["source_revision"] != before["metadata"]["source_revision"]
    for doc in (before, after):
        (section,) = doc["unfurled"]["sections"]
        assert section["url"] == host.url("/text")
        bounds = section["range"]
        assert unfurl_host.TEXT in doc["content"][bounds["start"] : bounds["end"]]
    if batch:
        assert host.requests == ["/text", "/text"]
    else:
        assert host.requests == ["/text"]
        assert after["unfurled"] == before["unfurled"]
        assert after["content"] == before["content"]
