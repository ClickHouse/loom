"""What inspect's `retirements` and a shared source's `sync.removed` tell an admin follows
the admin's labels, whatever the source's kind.

Each source's retirement records count every copy it retired, a copy whose removal entry
the admin does not hold included: a labelled write over the source's address stores the
entry and the sync's later writes keep the row's label, so once the entry's rule lapses
the admin is not served the copy, yet the records (`document_removals.retirement_summary`,
`last_listing`) and the turn's `removed` still count it. So inspect decides once, for
every source whose copies live in the namespace, whether the admin's label scope keeps
every row of the namespace (`sources._counts_decided`, `sources._retirements_read`), and
where it does not answers no `retirements` and `counts_withheld`; list and inspect answer
a shared source's `removed` as 0 to such a caller (`sources._withhold_unserved`).

Two worlds differ only in one copy the admin's labels hide: the same source, the same
pass, the same admin. Each source's own retirement path runs over the copies its world
holds, on clickhouse-local over the production tables. A defect these fail on: an answer
that tells the world with the hidden copy from the one without it, or an admin served
every row who is not answered the retirements.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.app import document_removals, served_counts, source_retirements, source_sync
from server.knowledge.app import sources as sources_app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import source_retirements as queue
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
# A removal entry a writer recorded because everyone in the org read `design`; `everyone`
# was revoked since, so it lapsed, and the admin does not read `design`.
ENTRY = "design#0:everyone"
GONE = "https://docs.example.com/gone"
KEPT = "https://docs.example.com/kept"

SERVED = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="handbook",
    kind="gdrive",
    source_id="11111111-2222-4333-8444-555555555555",
    access=domain.NAMESPACE_ACCESS,
    credential_mode="shared",
)
WORKER = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="wiki",
    kind="mcp",
    source_id="22222222-2222-4333-8444-555555555555",
    access=domain.NAMESPACE_ACCESS,
    credential_mode="worker",
)
CRAWL = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="drive",
    kind="gdrive",
    source_id="33333333-2222-4333-8444-555555555555",
    access=domain.MIRRORED_ACCESS,
    credential_mode="crawl",
    mirror="acl-" + "a" * 24,
)

# The admin: a lapsed entry of the namespace the request does not hold; and an admin who
# holds every entry and reads the namespace's shadow, served every row.
ADMIN_SCOPE = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, org=ORG)
EVERY_ROW = LabelScope(
    targets=(NS,),
    shadows={naming.shadow_of(NS): (7,)},
    loaded={naming.shadow_of(NS): frozenset({7})},
    org=ORG,
)
OP = "knowledge.source.inspect"


async def _insert_copy(ch: KeptCH, src: KnowledgeSource, uri: str, removed: list[str]) -> None:
    """A live copy of `src` in its home, as its sync writes it, carrying `removed`."""
    home, tag = domain.home(src)
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " actor, reach_removed) SELECT {org:String}, {ns:String}, {uri:String}, 'text',"
        " [{tag:String}], 1, {actor:String}, {removed:Array(String)}",
        {
            "org": ORG,
            "ns": home,
            "uri": uri,
            "tag": tag,
            "actor": domain.SYNC_WORKER_ACTOR,
            "removed": removed,
        },
    )


async def _live_copies(ch: KeptCH, src: KnowledgeSource) -> list[str]:
    """The source's live copies in its home, the candidates every retirement reads."""
    home, tag = domain.home(src)
    rows = await ch.query_all(
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND superseded_at IS NULL AND has(tags, {tag:String})"
        " ORDER BY source_uri",
        {"org": ORG, "ns": home, "tag": tag},
    )
    return [str(r["source_uri"]) for r in rows]


def _wire(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> None:
    """Every store read and write the retirements and inspect make goes to `ch`; the
    document delete and the audit row are the only stubs: the delete answers deleted for
    a live copy, as `knowledge.delete` does, and nothing is audited."""
    monkeypatch.setattr(documents_store, "_default_client", lambda: ch)
    monkeypatch.setattr(removals_store, "_default_client", lambda: ch)

    async def delete(input: Any, **_: Any) -> Any:
        live = await documents_store.get_one(
            input.org, input.namespace, input.source_uri, include_superseded=False
        )
        return SimpleNamespace(deleted=live is not None)

    async def bulk_delete(input: Any, **_: Any) -> None:
        return None

    async def emit(*_: Any, **__: Any) -> str:
        return ""

    async def no_holds(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", delete)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_sync.audit, "emit", emit)
    monkeypatch.setattr(source_retirements.audit, "emit", emit)
    monkeypatch.setattr(source_retirements.legal_holds, "held_documents", no_holds)


async def _retire_unlisted(ch: KeptCH, src: KnowledgeSource) -> int:
    """The source's pass: its listing names KEPT alone, so each other live copy is retired
    through the path its kind takes. Answers how many it retired: what a native turn adds
    to `turn.removed` (`source_sync.retire_left`) and stores as its state's `removed`."""
    unlisted = [u for u in await _live_copies(ch, src) if u != KEPT]
    if src is SERVED:
        # A native pass: `source_sync._retire_page`, with its real `retire` and `_free`.
        decided = document_removals.decided_for(src, "listing", listed=["kept"])
        done = await source_sync.retire_page(
            src, unlisted, cause="store_retired", decided=decided, pass_id="p1"
        )
        return len(done)
    if src is WORKER:
        # A worker's reported copies: `source_retirements.retire_listed`.
        item = queue.Retirement(
            ORG, NS, src.name, src.source_id, src.kind, NS, reason=queue.REPORTED
        )
        if unlisted:
            await source_retirements.retire_listed(
                item, unlisted, decided=document_removals.decided_for(src, "feed")
            )
        return len(unlisted)
    # A crawl's copies live in the mirror; inspect never reads its retirements.
    decided = document_removals.decided_for(src, "listing", listed=["kept"])
    done = await source_sync.retire_page(
        src, unlisted, cause="store_retired", decided=decided, pass_id="p1"
    )
    return len(done)


async def _world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    src: KnowledgeSource,
    *,
    hidden: bool,
    scope: LabelScope = ADMIN_SCOPE,
) -> Any:
    """Inspect's `retirements` and `counts_withheld` of `src` for an admin of `scope` after
    its pass, and what the pass retired, in the world with the hidden copy (`hidden`) or
    without it. The admin's count decision is inspect's (`_retirements_read`,
    `_counts_decided`)."""
    ch = KeptCH(tmp_path / ("a" if hidden else "b"), ddl("documents"), ddl("document_removals"))
    _wire(monkeypatch, ch)
    await _insert_copy(ch, src, KEPT, [])
    if hidden:
        await _insert_copy(ch, src, GONE, [ENTRY])
    retired = await _retire_unlisted(ch, src)

    async def scoped(_org: str, _targets: Any) -> LabelScope:
        return scope

    async def admin(_src: KnowledgeSource) -> bool:
        return True

    monkeypatch.setattr(label_scope, "scope", scoped)
    viewer: Any = SimpleNamespace(admin=admin)
    makes = await sources_app._retirements_read(src, viewer)
    counted = await sources_app._counts_decided(ORG, NS, makes, op=OP)
    output: Any = SimpleNamespace(retirements=None, counts_withheld=None)
    await sources_app._fill_retirements(src, output, viewer, counted=counted)
    shown = output.retirements
    timeless = {"counts": {"__all__": {"last_at"}}, "last_listing": {"at"}}
    answer = None if shown is None else shown.model_dump(mode="json", exclude=timeless)
    return (answer, output.counts_withheld), retired


def test_the_admin_is_not_served_the_hidden_copy() -> None:
    """The premise: the copy that carries ENTRY is not served to the admin, whose labels
    may hide a document of the namespace, and the other admin is served every row."""
    assert not label_scope.removals_admit(ADMIN_SCOPE, NS, [ENTRY])
    assert label_scope.removals_admit(ADMIN_SCOPE, NS, [])
    assert not label_scope.keeps_every_row(ADMIN_SCOPE, NS)
    assert label_scope.keeps_every_row(EVERY_ROW, NS)


async def test_the_count_decision_answers_false_for_the_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scope(_org: str, _targets: Any) -> LabelScope:
        return ADMIN_SCOPE

    monkeypatch.setattr(label_scope, "scope", scope)
    assert await served_counts.counts_whole(ORG, NS, op=OP) is False


@needs_clickhouse
@pytest.mark.retirement_records
@pytest.mark.parametrize("src", [SERVED, WORKER, CRAWL], ids=["served", "worker", "crawl"])
async def test_retirements_do_not_tell_of_a_copy_the_admin_is_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource
) -> None:
    """Fails when inspect's `retirements` of a source differs between a world with a
    retired copy the admin's labels hide and one without it, or a namespace source's
    answer does not say its counts were withheld."""
    with_hidden, _ = await _world(tmp_path, monkeypatch, src, hidden=True)
    without, _ = await _world(tmp_path, monkeypatch, src, hidden=False)
    assert with_hidden == without
    # A mirrored source's retirements go to no caller, so nothing is withheld of them.
    assert with_hidden == (None, None if src is CRAWL else True)


@needs_clickhouse
@pytest.mark.retirement_records
@pytest.mark.parametrize("src", [SERVED, WORKER], ids=["served", "worker"])
async def test_an_admin_served_every_row_is_answered_the_retirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource
) -> None:
    """Fails when an admin whose labels keep every row of the namespace is not answered a
    namespace source's retirements, the hidden copy's retirement included."""
    (answer, withheld), retired = await _world(
        tmp_path, monkeypatch, src, hidden=True, scope=EVERY_ROW
    )
    assert retired == 1 and withheld is None
    assert answer is not None and sum(c["count"] for c in answer["counts"]) == 1


@needs_clickhouse
@pytest.mark.retirement_records
async def test_a_shared_source_s_listed_sync_block_does_not_tell_of_the_hidden_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sync block list and inspect show a caller whose labels may hide a
    document of the namespace for a shared source answers another `removed` in the world
    with the hidden copy, or reads as counted: the turn stores what its retirement
    answered (`retire_left` adds it to `turn.removed`, `_write_state` stores it), and
    list and inspect withhold it (`_uncounted`, `_withhold_unserved`)."""
    blocks = []
    for hidden in (True, False):
        _, retired = await _world(tmp_path, monkeypatch, SERVED, hidden=hidden)
        state = {"detail": json.dumps({"status": "ok", "removed": retired})}
        entry: Any = SimpleNamespace(sync=sources_app._sync(SERVED, state), counts_withheld=None)
        uncounted = sources_app._uncounted([SERVED], False)
        sources_app._withhold_unserved([SERVED], [entry], uncounted)
        blocks.append((entry.sync.removed, entry.sync.status, entry.counts_withheld))
    assert blocks == [(0, "ok", True), (0, "ok", True)]
