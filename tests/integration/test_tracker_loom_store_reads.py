"""The tracker ops on a binding over Loom's store answer what Loom's own reads answer: an
item's evidence and a subject's links are knowledge.get's, similar items are search.query's
hits sent the binding's similar request, and the check's health counts the items whose id
follows their address until a sync of their source records GitHub's id. The handlers run
in this process over `synced_issues_corpus` (tests/integration/_tracker_loom_store.py)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.integration._tracker_loom_store import (
    BINDING,
    GADGET,
    NODE_3,
    OTHER_REPO,
    REPO,
    SOURCE,
    WIDGETS,
    Corpus,
    as_caller,
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

_ADDRESS = re.compile(r"github://(?P<repo>[^/]+/[^/]+)/issues/(?P<number>\d+)")


async def _fetched(corpus: Corpus, namespace: str, numbers: list[int], **kw: Any) -> Any:
    """knowledge.get of the issues `numbers` of `namespace`, in this process, addressed to
    `namespace`, as a caller's own read of them is."""
    from server.knowledge.api.models_knowledge import FetchItem, KnowledgeGetInput
    from server.knowledge.app.read_receipts import receipted_knowledge_get

    repo = REPO if namespace == corpus.team else OTHER_REPO
    items = [FetchItem(source_uri=corpus.address(n, repo), namespace=namespace) for n in numbers]
    return await receipted_knowledge_get(
        KnowledgeGetInput(org=corpus.org, namespace=namespace, items=items, **kw)
    )


async def _health(corpus: Corpus) -> Any:
    from server.tracker.api.models import TrackerSourceCheckInput
    from server.tracker.app.sources import handle_tracker_source_check

    checked = await handle_tracker_source_check(
        TrackerSourceCheckInput(org=corpus.org, name=BINDING)
    )
    assert checked.store == "loom" and checked.health is not None
    return checked.health


async def _projected_id(corpus: Corpus, ref: str) -> str:
    """The id the binding's item projection gives the issue `ref`."""
    from server.tracker.app import loom_gate
    from server.tracker.domain import store_loom
    from server.tracker.domain.namespaces import tracker_namespace

    cfg = tracker_namespace(corpus.org, corpus.tracker)
    assert cfg is not None and cfg.store_spec is not None
    scope = await loom_gate.read_scope(cfg)
    sql, params = store_loom.rewrite(
        f"SELECT id FROM {store_loom.LOOM_STORE_DB}.github_issues WHERE source_id = {{ref:String}}",
        cfg.store_spec,
        scope,
    )
    rows = await loom_gate.query_rows(
        sql,
        {**params, "ref": ref},
        scope=scope,
        tag="test",
        max_execution_s=None,
        query_settings=None,
    )
    assert len(rows) == 1, rows
    return str(rows[0]["id"])


async def test_ids_follow_addresses_until_catch_up(
    synced_issues_corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app.source_sync import run_sync
    from server.tracker.domain.item_ids import item_id

    corpus = synced_issues_corpus
    as_caller(corpus.reader())
    before = await _health(corpus)
    assert before.items == {"change": 0, "issue": len(WIDGETS) + 1}
    assert (before.ids_follow_addresses, before.unreadable_namespaces) == (1, 0)
    unkeyed = await _projected_id(corpus, f"{REPO}#3")
    assert unkeyed != str(item_id("issue", NODE_3))

    # GitHub now answers issue 3 with its node id, at the revision stored
    number, title, _, minute = WIDGETS[2]
    corpus.hub.issue(
        REPO,
        number,
        title=title,
        body=f"{title}: seen on every start.",
        node_id=NODE_3,
        created=minute,
        updated=minute,
    )
    corpus.hub.install(monkeypatch)
    as_caller(None)  # a sync turn acts for no caller
    done = await run_sync(org=corpus.org, namespace=corpus.team, only=SOURCE)
    assert done.failed == 0, done.errors

    as_caller(corpus.reader())
    after = await _health(corpus)
    assert (after.ids_follow_addresses, after.unreadable_namespaces) == (0, 0)
    assert await _projected_id(corpus, f"{REPO}#3") == str(item_id("issue", NODE_3))


async def test_links_and_item_equal_fetch(synced_issues_corpus: Corpus) -> None:
    from server.knowledge.api.models_links import LinksRequest
    from server.tracker.api.models import TrackerItemInput, TrackerLinksInput
    from server.tracker.app.handlers import handle_tracker_item, handle_tracker_links
    from server.tracker.app.loom_reads import EVIDENCE_FIELDS

    corpus = synced_issues_corpus
    as_caller(corpus.reader())
    numbers = [n for n, *_ in WIDGETS]
    served = await handle_tracker_item(
        TrackerItemInput(org=corpus.org, namespace=corpus.tracker, numbers=numbers)
    )
    assert not served.tracker_unavailable and served.unknown == []
    fetched = await _fetched(corpus, corpus.team, numbers, fields=list(EVIDENCE_FIELDS))
    expected = {}
    for n, item in zip(numbers, fetched.items, strict=True):
        assert item.found
        data = item.model_dump(mode="json")
        expected[n] = {k: data.get(k) for k in ("source_uri", "namespace", *EVIDENCE_FIELDS)}
    assert {i["number"]: i.get("evidence") for i in served.items} == expected
    assert expected[1]["title"] == f"#1 {WIDGETS[0][1]}"

    for n in numbers:
        links = await handle_tracker_links(
            TrackerLinksInput(org=corpus.org, namespace=corpus.tracker, issue_number=n)
        )
        read = await _fetched(corpus, corpus.team, [n], links=LinksRequest(), fields=["source_uri"])
        assert read.graph is not None and not read.graph.truncated
        assert links.edges == list(read.graph.edges), n
    subject = await handle_tracker_links(
        TrackerLinksInput(org=corpus.org, namespace=corpus.tracker, issue_number=1)
    )
    assert subject.edges is not None
    linked = {(e.from_, e.relation) for e in subject.edges}
    assert {
        (corpus.address(2), "duplicated_by"),
        (corpus.address(4), "referenced_by"),
        (corpus.address(GADGET, OTHER_REPO), "referenced_by"),
    } <= linked, linked


async def test_similar_equals_search(synced_issues_corpus: Corpus) -> None:
    from server.memory.app.loom_search.handler import handle_search
    from server.tracker.api.models import TrackerSimilarInput
    from server.tracker.app import loom_gate, loom_reads
    from server.tracker.app.similar import handle_tracker_similar
    from server.tracker.domain.namespaces import tracker_namespace

    corpus = synced_issues_corpus
    as_caller(corpus.reader())
    text, top_k = "crash on start", 3
    served = await handle_tracker_similar(
        TrackerSimilarInput(org=corpus.org, namespace=corpus.tracker, text=text, top_k=top_k)
    )
    assert not served.tracker_unavailable and served.legs == {"search": "served"}

    cfg = tracker_namespace(corpus.org, corpus.tracker)
    assert cfg is not None and cfg.store_spec is not None
    reach, searched = loom_reads.similar_scope(cfg, await loom_gate.read_scope(cfg))
    request = loom_reads.similar_request(
        cfg,
        cfg.store_spec,
        reach,
        searched,
        None,
        text=text,
        frames=[],
        families=sorted(served.query["families"]),
        top_k=top_k,
    )
    answer = await handle_search(request)
    hits = [
        (found["repo"], int(found["number"]))
        for hit in (answer.knowledge or {}).get("results") or []
        if (found := _ADDRESS.fullmatch(str(hit.get("source_uri") or ""))) is not None
    ]
    assert hits, answer.knowledge
    assert [(i["repo"], i["number"]) for i in served.items] == hits[:top_k]
