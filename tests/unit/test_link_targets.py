"""What a write's `derived_from` may name: a source the caller reads, at its live revision
or an older one; a deleted source only where the page already links it at that revision.

A defect these fail on: a refusal whose text says whether the source exists (a caller
learns of a document it cannot read); a deleted source newly linked; a rebuild refused
for keeping a deleted source the page already names; an unverified permission read as a
refusal instead of a retry; a reindexed source named at its old revision read with no
first revision of its text; a namespace's addresses bound in one list past what a form
field carries."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.authz import Role
from server.core import ch_params
from server.core.errors import BackendUnavailableError, ValidationError
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.app import link_targets
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.store.documents import DocumentHead

ORG, NS, PAGE = "acme", "docs", "kb/summary.md"
HIDDEN = "private"


class _World:
    """Heads by address, namespaces the caller reads, the page's live edges."""

    def __init__(self) -> None:
        self.heads: dict[tuple[str, str], DocumentHead] = {
            (NS, "kb/a.md"): DocumentHead(41, "h3", "-", 3),
            (NS, "kb/gone.md"): DocumentHead(42, "h5", "-", 5, deleted=True),
            (HIDDEN, "kb/a.md"): DocumentHead(43, "h1", "-", 1),
        }
        self.reach: dict[str, bool | None] = {NS: True, HIDDEN: False}
        self.edges: list[dict[str, Any]] = []
        self.parses: dict[tuple[str, str], dict[str, Any]] = {}
        self.reads: list[list[str]] = []  # the addresses of each heads read
        self.parse_reads: list[list[tuple[str, str]]] = []  # those of each parse-record read

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def row_reach(org: str, ns: str, role: Role) -> bool | None:
            assert role is Role.VIEWER
            return self.reach.get(ns, False)

        async def served(org: str, ns: str, uris: list[str]) -> list[str]:
            return list(uris)

        async def document_heads(
            org: str, ns: str, uris: list[str], *, deleted: bool
        ) -> dict[str, DocumentHead]:
            self.reads.append(list(uris))
            found = {u: self.heads[(ns, u)] for u in uris if (ns, u) in self.heads}
            return {u: h for u, h in found.items() if deleted or not h.deleted}

        world = self

        class ParsesCH:
            async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
                keys = params["keys"]
                world.parse_reads.append(list(keys))
                found = [k for k in keys if k in world.parses]
                return [
                    {"namespace": ns, "source_uri": u, **world.parses[(ns, u)]} for ns, u in found
                ]

        async def of_documents(org: str, docs: list[tuple[str, str]]) -> list[dict[str, Any]]:
            return [e for e in self.edges if (e["namespace"], e["source_uri"]) in docs]

        monkeypatch.setattr(link_targets, "row_reach", row_reach)
        monkeypatch.setattr(link_targets.copy_freshness, "served", served)
        monkeypatch.setattr(link_targets.documents, "document_heads", document_heads)
        monkeypatch.setattr(link_targets.document_parses, "_default_client", ParsesCH)
        monkeypatch.setattr(link_targets.document_links, "of_documents", of_documents)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    w.install(monkeypatch)
    return w


def _src(uri: str, revision: int, namespace: str | None = None) -> DerivedFromIn:
    return DerivedFromIn(namespace=namespace, source_uri=uri, revision=revision)


async def _refusal(*sent: DerivedFromIn) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        await link_targets.resolve(ORG, NS, PAGE, derived_from=list(sent))
    return caught.value


@pytest.mark.asyncio
async def test_a_source_at_its_live_or_an_older_revision_resolves(world: _World) -> None:
    plan = await link_targets.resolve(ORG, NS, PAGE, derived_from=[_src("kb/a.md", 2)])
    assert plan is not None
    (r,) = plan.derived_from
    assert (r.index, r.namespace, r.source_uri, r.revision) == (0, NS, "kb/a.md", 2)
    assert r.head == TargetHead(3, "h3", "-", False, 0)
    assert await link_targets.resolve(ORG, NS, PAGE, derived_from=None) is None
    assert await link_targets.resolve(ORG, NS, PAGE, derived_from=[]) == link_targets.LinkPlan(())


@pytest.mark.asyncio
async def test_many_long_addresses_are_read_a_form_field_at_a_time(world: _World) -> None:
    """Fails when a namespace's addresses, or the parse records of what was found, go in
    one bound list: past ClickHouse's field limit the read fails, and the links leg fails
    on that page on every pass."""
    uris = [f"kb/{i:04d}/{'x' * 300}.md" for i in range(1000)]
    world.heads |= {
        (NS, u): DocumentHead(i, "h", "-", 1, deleted=i % 2 == 1) for i, u in enumerate(uris)
    }
    targets = [(NS, u) for u in uris]
    live = await link_targets.document_heads(ORG, targets)
    assert set(live) == set(targets[::2])
    assert len(world.reads) > 1 and all(ch_params.fits(read) for read in world.reads)
    assert sorted(u for read in world.reads for u in read) == uris
    world.reads.clear()
    assert len(await link_targets.heads(ORG, targets)) == len(uris)
    for reads in (world.reads, world.parse_reads):
        assert len(reads) > 1 and all(ch_params.fits(read) for read in reads)
    assert [k for read in world.parse_reads for k in read] == targets


@pytest.mark.asyncio
async def test_every_unusable_source_is_refused_with_one_text(world: _World) -> None:
    refusals = [
        await _refusal(_src("kb/missing.md", 1)),
        await _refusal(_src("kb/a.md", 1, HIDDEN)),
        await _refusal(_src("kb/a.md", 4)),
        await _refusal(_src("kb/gone.md", 5)),
        await _refusal(_src(PAGE, 1)),
    ]
    details = {tuple(sorted(r.to_detail().items())) for r in refusals}
    assert len(details) == 1, details
    detail = refusals[0].to_detail()
    assert (detail["reason"], detail["index"]) == ("derived_from_unknown", 0)
    assert "derived_from[0]" in detail["message"]
    assert HIDDEN not in detail["message"] and "kb/" not in detail["message"]


@pytest.mark.asyncio
async def test_a_second_entry_for_one_source_is_refused_at_its_index(world: _World) -> None:
    refusal = await _refusal(_src("kb/a.md", 3), _src("kb/a.md", 2, NS))
    assert refusal.extra["index"] == 1 and "derived_from[1]" in refusal.message


@pytest.mark.asyncio
async def test_a_deleted_source_resolves_only_where_the_page_links_it_at_that_revision(
    world: _World,
) -> None:
    world.edges = [
        {
            "namespace": NS,
            "source_uri": PAGE,
            "target_namespace": NS,
            "target_uri": "kb/gone.md",
            "target_revision": 4,
        }
    ]
    plan = await link_targets.resolve(ORG, NS, PAGE, derived_from=[_src("kb/gone.md", 4)])
    assert plan is not None and plan.derived_from[0].head.deleted
    await _refusal(_src("kb/gone.md", 5))


@pytest.mark.asyncio
async def test_an_unverified_permission_is_a_retry(world: _World) -> None:
    world.reach[HIDDEN] = None
    with pytest.raises(BackendUnavailableError):
        await link_targets.resolve(ORG, NS, PAGE, derived_from=[_src("kb/a.md", 1, HIDDEN)])


@pytest.mark.asyncio
async def test_a_bulk_refusal_names_its_entry(world: _World) -> None:
    with pytest.raises(ValidationError) as caught:
        await link_targets.resolve_many(
            ORG, NS, [("kb/one.md", None), ("kb/two.md", [_src("kb/missing.md", 1)])]
        )
    assert caught.value.extra == {"reason": "derived_from_unknown", "index": 0, "entry": 1}
    assert "entries[1].derived_from[0]" in caught.value.message


@pytest.mark.asyncio
async def test_a_bulk_address_fault_is_named_before_an_earlier_entrys_unusable_source(
    world: _World,
) -> None:
    """An address fault needs no read, so it is found before any entry's source is read:
    a later entry naming its own page is refused over an earlier one's missing source."""
    with pytest.raises(ValidationError) as caught:
        await link_targets.resolve_many(
            ORG,
            NS,
            [("kb/one.md", [_src("kb/missing.md", 1)]), ("kb/two.md", [_src("kb/two.md", 1)])],
        )
    assert caught.value.extra == {"reason": "derived_from_unknown", "index": 0, "entry": 1}


@pytest.mark.asyncio
async def test_a_reindexed_source_reads_the_first_revision_of_its_text(world: _World) -> None:
    world.heads[(NS, "kb/a.md")] = DocumentHead(44, "h3", "-", 4)
    world.parses[(NS, "kb/a.md")] = {
        "revision": 3,
        "content_sha256": "h3",
        "doc_version": 40,
        "tombstoned_at": None,
    }
    heads = await link_targets.heads(ORG, [(NS, "kb/a.md")])
    head = heads[(NS, "kb/a.md")]
    assert head == TargetHead(4, "h3", "-", False, 3)
    assert head.holds_live_text(3) and not head.holds_live_text(2)


@pytest.mark.asyncio
async def test_readable_leaves_out_what_the_caller_cannot_read(world: _World) -> None:
    world.reach["unverified"] = None
    got = await link_targets.readable(
        ORG, [(NS, "kb/a.md"), (HIDDEN, "kb/a.md"), ("unverified", "kb/x.md")]
    )
    assert got == {(NS, "kb/a.md")}
    with pytest.raises(BackendUnavailableError):
        await link_targets.readable(ORG, [("unverified", "kb/x.md")], verified=True)
