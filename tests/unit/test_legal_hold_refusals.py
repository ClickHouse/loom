"""The three layers that keep a held document: the ops' refusal and its wording, the
funnel's backstop under every tombstone, and the internal callers that keep the
document on the backstop's error."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.knowledge.app import legal_holds, source_claims, writes
from server.knowledge.store import documents
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture


@pytest.fixture
def held(world: HoldsWorld) -> HoldsWorld:
    world.doc("docs://a/1", "a", title="Weekly planning")
    world.doc("docs://a/2", "a")
    world.doc("docs://free", "b")
    world.doc("docs://contract.pdf", title="Acme MSA")
    world.seed(7, ("source", "a"))
    world.seed(9, ("document", "docs://contract.pdf"), reason="Matter 2026-15")
    return world


def refuse(uris: list[str], verb: str = "delete", admin: bool | None = None) -> LegalHoldError:
    with pytest.raises(LegalHoldError) as e:
        asyncio.run(legal_holds.assert_not_held(ORG, NS, uris, verb=verb, caller_is_admin=admin))
    return e.value


def test_an_admin_reads_the_matter_the_placer_and_the_date(held: HoldsWorld) -> None:
    e = refuse(["docs://a/1"], admin=True)
    assert e.message == (
        "'Weekly planning' is on legal hold H-7 (Matter 2026-14), placed by ana@acme.com on "
        "2026-12-03, so it can't be deleted while the hold covers it."
    )
    assert "release" not in e.message.lower()
    assert e.extra == {
        "source_uri": "docs://a/1",
        "held": ["docs://a/1"],
        "held_count": 1,
        "hold_ids": ["H-7"],
    }


def test_a_document_target_is_refused_by_address(held: HoldsWorld) -> None:
    e = refuse(["docs://contract.pdf"], verb="move", admin=True)
    assert e.message.startswith("'Acme MSA' is on legal hold H-9 (Matter 2026-15)")
    assert e.message.endswith("so it can't be moved while the hold covers it.")


def test_anyone_else_reads_no_hold(held: HoldsWorld) -> None:
    held.admin = False
    e = refuse(["docs://a/1"])
    assert e.message == (
        "A namespace admin has preserved this document, so it can't be deleted or moved now."
    )
    assert "hold_ids" not in e.extra


def test_several_documents_name_every_held_one(held: HoldsWorld) -> None:
    uris = ["docs://a/1", "docs://free", "docs://contract.pdf", "docs://a/2"]
    admin = refuse(uris, admin=True)
    assert (
        admin.message
        == "3 of these 4 documents are on legal hold (H-7, H-9), so nothing was deleted."
    )
    assert admin.extra["held"] == ["docs://a/1", "docs://contract.pdf", "docs://a/2"]
    assert admin.extra["held_count"] == 3 and admin.extra["hold_ids"] == ["H-7", "H-9"]
    other = refuse(uris, verb="move", admin=False)
    assert (
        other.message
        == "A namespace admin has preserved 3 of these 4 documents, so nothing was moved."
    )


def test_a_retag_says_to_keep_the_tags(held: HoldsWorld) -> None:
    assert refuse(["docs://a/1"], verb="retag", admin=False).message.endswith(
        "Keep them in the write."
    )
    assert refuse(["docs://a/1", "docs://a/2"], verb="retag", admin=True).message.endswith(
        "Keep their source tags in the write."
    )


def test_one_held_of_several_is_said_in_the_singular(held: HoldsWorld) -> None:
    assert refuse(["docs://a/1", "docs://free"], admin=True).message == (
        "1 of these 2 documents is on legal hold (H-7), so nothing was deleted."
    )


def test_nothing_held_passes(held: HoldsWorld) -> None:
    asyncio.run(legal_holds.assert_not_held(ORG, NS, ["docs://free"], verb="delete"))


def test_no_address_reads_no_hold(held: HoldsWorld) -> None:
    held.unreadable = True  # a read would refuse
    asyncio.run(legal_holds.assert_not_held(ORG, NS, [], verb="delete"))


def test_unreadable_holds_refuse_with_the_verbs_words(held: HoldsWorld) -> None:
    held.unreadable = True
    with pytest.raises(HoldsUnreadableError) as e:
        asyncio.run(legal_holds.assert_not_held(ORG, NS, ["docs://free"], verb="move"))
    assert "nothing was moved" in e.value.message


def test_more_holds_than_a_build_takes_read_as_unreadable(held: HoldsWorld) -> None:
    for n in range(10, 211):
        held.seed(n, ("document", f"docs://x/{n}"))
    with pytest.raises(HoldsUnreadableError):
        asyncio.run(legal_holds.assert_not_held(ORG, NS, ["docs://free"], verb="delete"))


# ---- the ops call it before any claim ----


@pytest.fixture
def no_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("a held document must be refused before its claim")
        yield

    monkeypatch.setattr(source_claims, "holding_source", never)
    monkeypatch.setattr(source_claims, "holding_sources", never)


def test_delete_and_bulk_delete_refuse_first(held: HoldsWorld, no_claims: None) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput, KnowledgeDeleteInput

    with pytest.raises(LegalHoldError):
        asyncio.run(
            writes.handle_knowledge_delete(
                KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri="docs://a/1")
            )
        )
    with pytest.raises(LegalHoldError) as e:
        asyncio.run(
            writes.handle_knowledge_bulk_delete(
                KnowledgeBulkDeleteInput(
                    org=ORG, namespace=NS, source_uris=["docs://free", "docs://a/2", "docs://a/2"]
                )
            )
        )
    assert e.value.extra["held"] == ["docs://a/2"]
    assert held.writes == []


def _row(uri: str, tags: list[str]) -> Any:
    return SimpleNamespace(source_uri=uri, tags=tags)


def test_dropping_a_held_source_tag_is_refused(held: HoldsWorld) -> None:
    keep = {"docs://a/1": (_row("docs://a/1", ["source:a"]), ["source:a", "team"])}
    asyncio.run(legal_holds.assert_tags_kept(ORG, NS, keep))
    drop = {"docs://a/1": (_row("docs://a/1", ["source:a"]), ["team"])}
    with pytest.raises(LegalHoldError):
        asyncio.run(legal_holds.assert_tags_kept(ORG, NS, drop))
    fresh = {"docs://new": (None, [])}
    asyncio.run(legal_holds.assert_tags_kept(ORG, NS, fresh))


# ---- the funnel's backstop ----


def _tombstone(uri: str, tags: list[str] | None = None, ns: str = NS) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "source_uri": uri,
        "tags": tags or [],
        "superseded_at": "2026-12-04 10:00:00",
    }


@pytest.fixture
def no_publish(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    published: list[Any] = []

    async def publish(rows: Any, **_: Any) -> None:
        published.extend(rows)

    monkeypatch.setattr(documents, "publish", publish)
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    return published


class _Admits:
    def admits(self, row: Any) -> bool:
        return True


def test_the_funnel_refuses_a_held_tombstone_by_head_tags(
    held: HoldsWorld, no_publish: list[Any]
) -> None:
    with pytest.raises(LegalHoldError) as e:
        asyncio.run(
            documents.insert_many(
                [_tombstone("docs://free"), _tombstone("docs://a/1")],
                admission=_Admits(),  # type: ignore[arg-type]
                over={},
            )
        )
    assert e.value.extra == {"source_uri": "docs://a/1", "held": ["docs://a/1"], "held_count": 1}
    assert "hold_ids" not in e.value.extra
    assert no_publish == []


def test_the_funnel_reads_the_holds_of_each_namespace_it_tombstones_in(
    held: HoldsWorld, no_publish: list[Any]
) -> None:
    held.doc("docs://o/1", "a", ns="other")
    held.seed(3, ("source", "a"), ns="other")
    with pytest.raises(LegalHoldError) as e:
        asyncio.run(
            documents.insert_many(
                [_tombstone("docs://free"), _tombstone("docs://o/1", ns="other")],
                admission=_Admits(),  # type: ignore[arg-type]
                over={},
            )
        )
    assert e.value.extra["held"] == ["docs://o/1"]
    assert no_publish == []


def test_the_funnel_reads_the_rows_own_tags(held: HoldsWorld, no_publish: list[Any]) -> None:
    with pytest.raises(LegalHoldError):
        asyncio.run(
            documents.insert_many(
                [_tombstone("docs://not-in-clickhouse-yet", ["source:a"])],
                admission=_Admits(),  # type: ignore[arg-type]
                over={},
            )
        )


def test_the_funnel_lets_a_free_tombstone_and_any_live_row_through(
    held: HoldsWorld, no_publish: list[Any]
) -> None:
    live = {**_tombstone("docs://a/1", ["source:a"]), "superseded_at": None}
    asyncio.run(
        documents.insert_many(
            [_tombstone("docs://free"), live],
            admission=_Admits(),  # type: ignore[arg-type]
            over={},
        )
    )
    assert len(no_publish) == 2


def test_the_funnel_fails_closed(held: HoldsWorld, no_publish: list[Any]) -> None:
    held.unreadable = True
    with pytest.raises(HoldsUnreadableError) as e:
        asyncio.run(
            documents.insert_many(
                [_tombstone("docs://free")],
                admission=_Admits(),  # type: ignore[arg-type]
                over={},
            )
        )
    assert "nothing was deleted" in e.value.message
    assert no_publish == []


# ---- internal callers keep the document ----


@pytest.fixture
def delete_refused(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    tried: list[str] = []

    async def refused(input: Any, *, review_route: str = "") -> Any:
        tried.append(input.source_uri)
        raise LegalHoldError(
            "held", source_uri=input.source_uri, held=[input.source_uri], held_count=1
        )

    monkeypatch.setattr(writes, "handle_knowledge_delete", refused)
    return tried


def test_a_sync_retirement_keeps_a_held_document(
    monkeypatch: pytest.MonkeyPatch, delete_refused: list[str]
) -> None:
    from server.knowledge.app import source_sync

    async def free(src: Any, uri: str) -> bool:
        return True

    monkeypatch.setattr(source_sync, "_free", free)
    monkeypatch.setattr(source_sync, "home", lambda src: (NS, None))
    src = SimpleNamespace(org=ORG, namespace=NS, name="a", source_id="id-a")
    assert asyncio.run(source_sync.retire(src, "docs://a/1")) is False  # type: ignore[arg-type]
    assert delete_refused == ["docs://a/1"]


def test_a_repository_retirement_keeps_a_held_document(
    monkeypatch: pytest.MonkeyPatch, delete_refused: list[str]
) -> None:
    from server.code.app.index import repo_documents

    async def ours(org: str, ns: str, uri: str) -> Any:
        return SimpleNamespace(actor=repo_documents.ACTOR)

    monkeypatch.setattr(repo_documents.address_copies, "held", ours)
    cfg = SimpleNamespace(org=ORG, namespace=NS)
    assert asyncio.run(repo_documents._retire(cfg, "docs://a/1")) is False
    assert delete_refused == ["docs://a/1"]
