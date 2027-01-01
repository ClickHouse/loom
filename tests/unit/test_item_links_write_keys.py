"""The `keys` class of a derivation record: a derive stamps the digest the write path
keyed the chunks under, or a check compared them under, and otherwise keeps the record's
part; the sync's `behind` never compares it. A defect these fail on: a derive from stored
text that drops or rewrites the `keys` part, a record rewritten only for its `keys`
part, a copy marked behind for a class no derive brings current, a check's digest
stamped on a head a later write replaced, and a failed derive whose pending record
drops the `keys` part its repair then copies, a write's that copied its chunks
included."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from server.knowledge.app import item_links_write
from server.knowledge.app.item_links_write import catch_up, on_wave
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import (
    KEYS_CLASS,
    SourceProfile,
    class_digests,
    digest_parts,
    digest_text,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_item_links_write import NS, ORG, SID, Store, doc, stored
from tests.unit.test_item_links_write import contributing as contributing  # the fixture
from tests.unit.test_item_links_write import heads as heads  # the fixture
from tests.unit.test_item_links_write import links as links  # the fixture

ERROR_KEYS: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
    "address": {"template": "https://errors.example.com/{code}", "context": "none"},
    "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
}
KEYED = SourceProfile.model_validate({"extractors": [ERROR_KEYS]})
SOURCE = KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="web", source_id=SID)


def _store_profile(store: Store, p: SourceProfile) -> None:
    store.registered[(NS, "docs")] = SID
    store.profiles = [
        {
            "namespace": NS,
            "source_name": "docs",
            "source_id": SID,
            "kind": kind,
            "rule_id": rule_id,
            "value": json.dumps(value),
            "version": 1,
        }
        for kind, rule_id, value in profiles.encode(p, 1, extra={})
    ]


def _keys_part(store: Store, uri: str) -> str:
    record = store.record(uri)
    assert record is not None
    return digest_parts(record["profile_digest"]).get(KEYS_CLASS, "")


def _with_keys(store: Store, uri: str, digest: str) -> None:
    """A newer version of the item's record, its `keys` part `digest`."""
    record = store.record(uri)
    assert record is not None
    parts = {**digest_parts(record["profile_digest"]), KEYS_CLASS: digest}
    store.records.append(
        {**record, "profile_digest": digest_text(parts), "version": record["version"] + 1}
    )


def test_keys_is_applied_by_the_write_path_and_never_derived() -> None:
    assert KEYS_CLASS in item_links_write.WRITE_PATH_CLASSES
    assert KEYS_CLASS not in item_links_write.derive_classes()


async def test_derive_without_a_keys_digest_copies_the_record_part(
    links: Store, contributing: None
) -> None:
    uri = "kb://docs/d.md"
    _store_profile(links, KEYED)
    await on_wave([stored(doc(uri, refs=["kb://docs/x.md"]))])
    _with_keys(links, uri, "k1")
    mark = links.mark()
    await on_wave([stored(doc(uri, refs=["kb://docs/x.md"]))])
    assert links.since(mark) == []
    await on_wave([stored(doc(uri, refs=["kb://docs/y.md"]))])
    assert "records" in links.since(mark) and _keys_part(links, uri) == "k1"
    await on_wave([replace(stored(doc(uri, refs=["kb://docs/y.md"])), keys_digest="k2")])
    assert _keys_part(links, uri) == "k2"


async def test_a_write_under_a_profile_without_key_outputs_drops_the_keys_part(
    links: Store, contributing: None
) -> None:
    uri = "kb://docs/d.md"
    await on_wave([stored(doc(uri))])
    _with_keys(links, uri, "k1")
    await on_wave([replace(stored(doc(uri)), keys_digest="")])
    assert _keys_part(links, uri) == ""


async def test_behind_ignores_the_keys_class(links: Store, contributing: None) -> None:
    uri = "kb://docs/d.md"
    _store_profile(links, KEYED)
    assert class_digests(KEYED, (KEYS_CLASS,))[KEYS_CLASS] not in ("", "k1")
    await on_wave([stored(doc(uri))])
    _with_keys(links, uri, "k1")
    copies = [{"source_uri": uri, "revision": "1"}]
    await item_links_write.behind(SOURCE, copies)
    assert "links_behind" not in copies[0]


async def test_catch_up_stamps_keys_only_at_the_checked_revision(
    links: Store, contributing: None, heads: dict[str, DocumentRow]
) -> None:
    checked, moved = "kb://docs/d.md", "kb://docs/e.md"
    _store_profile(links, KEYED)
    await on_wave([stored(doc(checked, revision=7)), stored(doc(moved, revision=8))])
    _with_keys(links, checked, "k1")
    _with_keys(links, moved, "k1")
    heads.update({checked: doc(checked, revision=7), moved: doc(moved, revision=8)})
    keys_checked = {checked: (7, "k2"), moved: (7, "k2")}
    await catch_up(SOURCE, [checked, moved], lambda: False, keys_checked=keys_checked)
    assert (_keys_part(links, checked), _keys_part(links, moved)) == ("k2", "k1")


async def test_a_failed_wave_keeps_the_writes_keys_digest_for_its_repair(
    links: Store,
    contributing: None,
    heads: dict[str, DocumentRow],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uri = "kb://docs/d.md"
    _store_profile(links, KEYED)
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    links.fail["links"] = 1
    row = doc(uri, refs=["kb://docs/x.md"])
    await on_wave([replace(stored(row), keys_digest="k1")])
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("pending", "k1")
    heads[uri] = row
    assert (await catch_up(SOURCE, [], lambda: False)).derived == 1
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("current", "k1")


@pytest.mark.parametrize(("written", "kept"), [(None, "k1"), ("", "")])
async def test_a_failed_wave_of_a_write_that_stored_no_chunks_keeps_the_records_keys_part(
    links: Store,
    contributing: None,
    heads: dict[str, DocumentRow],
    monkeypatch: pytest.MonkeyPatch,
    written: str | None,
    kept: str,
) -> None:
    """A tag rewrite or a re-flag copies the chunks, keys and all, and names no digest:
    its pending record, and the repair after it, keep the part that names them. New
    chunks keyed by no key output name ''. A defect: the part dropped for a copy, the
    item read behind on keys while its chunks hold them."""
    uri = "kb://docs/d.md"
    _store_profile(links, KEYED)
    await on_wave([stored(doc(uri))])
    _with_keys(links, uri, "k1")
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    links.fail["links"] = 1
    row = doc(uri, refs=["kb://docs/x.md"])
    await on_wave([replace(stored(row), keys_digest=written)])
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("pending", kept)
    heads[uri] = row
    assert (await catch_up(SOURCE, [], lambda: False)).derived == 1
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("current", kept)


async def test_a_failed_catch_up_keeps_the_records_keys_part(
    links: Store,
    contributing: None,
    heads: dict[str, DocumentRow],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derive from stored text rewrites no chunk, so the record it leaves pending still
    names the profile they were keyed under, and the repair after it keeps that."""
    uri = "kb://docs/d.md"
    _store_profile(links, KEYED)
    await on_wave([stored(doc(uri))])
    _with_keys(links, uri, "k1")
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    links.fail["links"] = 1
    heads[uri] = doc(uri, refs=["kb://docs/x.md"])
    assert (await catch_up(SOURCE, [uri], lambda: False)).derived == 0
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("pending", "k1")
    assert (await catch_up(SOURCE, [], lambda: False)).derived == 1
    assert (links.record(uri)["state"], _keys_part(links, uri)) == ("current", "k1")
