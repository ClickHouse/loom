"""The reconcile leg's paging: an org's first cycle pages its trunk code namespaces
first, a cycle that re-parsed nothing rests the org, focus items are split, served and
deleted, and claim waves are bounded by count and by text.

A defect these fail on: a first cycle that reaches repository documents last (their
baselines start hours late), a cursor left on the trunk phase after it ended, an org that
pages again at once after a quiet cycle, a focus item that names more than 1,000
documents or outlives its pass, a wave that reads more than 32 MiB of text, and a
document that fails to plan without the pass counting the failure."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import memory_links as code
from server.knowledge.app import anchor_reconcile, anchoring, mark_writes
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow
from server.settings import settings
from server.workers import pass_context

ORG = "acme"


class _Cursors:
    """The anchor worker's cursors in memory."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def read(self, name: str, *, namespace: str) -> str:
        return self.values.get(name, "")

    async def write(self, name: str, value: str, *, namespace: str) -> None:
        self.values[name] = value

    async def prefix(self, prefix: str, *, namespace: str) -> dict[str, str]:
        return {k: v for k, v in self.values.items() if k.startswith(prefix) and v}

    async def delete(self, names: list[str], *, namespace: str) -> None:
        for n in names:
            self.values.pop(n, None)


def _row(ns: str, uri: str) -> dict[str, Any]:
    return {"namespace": ns, "source_uri": uri, "content_bytes": 10}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cursors = _Cursors()
    pages: list[dict[str, Any]] = []
    docs = {
        "acme-billing": [_row("acme-billing", "repo-doc:r1:README.md")],
        "docs": [_row("docs", f"doc://{i}.md") for i in range(3)],
    }

    async def page(org: str, after: Any, *, batch: int, namespaces: Any = None, **_: Any):
        pages.append({"after": after, "namespaces": namespaces})
        rows = [r for ns in sorted(docs) for r in docs[ns]]
        if namespaces is not None:
            rows = [r for r in rows if r["namespace"] in namespaces]
        if after is not None:
            rows = [r for r in rows if (r["namespace"], r["source_uri"]) > tuple(after)]
        return rows[:batch]

    reparsed: list[list[tuple[str, str]]] = []

    async def rows_of(org: str, rows: Any, result: Any) -> int:
        keys = [(r["namespace"], r["source_uri"]) for r in rows]
        reparsed.append(keys)
        return len(keys) if world_state["stale"] else 0

    world_state: dict[str, Any] = {"stale": True}
    monkeypatch.setattr(code, "link_cursor", cursors.read)
    monkeypatch.setattr(code, "set_link_cursor", cursors.write)
    monkeypatch.setattr(code, "worker_cursors", cursors.prefix)
    monkeypatch.setattr(code, "delete_worker_cursors", cursors.delete)
    monkeypatch.setattr(code, "followed_trunks", lambda: {(ORG, "acme-billing"), ("o2", "x")})
    monkeypatch.setattr(documents, "reconcile_page", page)
    monkeypatch.setattr(anchor_reconcile, "_reconcile_rows", rows_of)
    monkeypatch.setattr(settings, "code_doc_anchors_reconcile_batch", 2)
    return {"cursors": cursors, "pages": pages, "reparsed": reparsed, "state": world_state}


async def test_a_first_cycle_pages_the_orgs_trunks_first(world: dict[str, Any]) -> None:
    result = AnchorPassResult()
    for _ in range(4):
        await anchor_reconcile._org(ORG, result)
    assert [p["namespaces"] for p in world["pages"]] == [["acme-billing"], None, None, None]
    assert world["reparsed"][0] == [("acme-billing", "repo-doc:r1:README.md")]
    # the whole pass reads every namespace, the trunk's again
    assert [k for keys in world["reparsed"][1:] for k in keys] == [
        ("acme-billing", "repo-doc:r1:README.md"),
        ("docs", "doc://0.md"),
        ("docs", "doc://1.md"),
        ("docs", "doc://2.md"),
    ]
    cur = await anchor_reconcile.reconcile_cursor(ORG).read()
    assert cur["reconciled_at"] and cur["after"] is None and "trunks_done" not in cur
    # a cycle that re-parsed something runs once more before it rests
    assert cur["rest_until"] == ""


async def test_an_org_rests_after_a_cycle_that_reparsed_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world["state"]["stale"] = False
    await anchor_reconcile.reconcile_cursor(ORG).write(
        {"after": None, "reconciled_at": "2026-11-01T00:00:00.000+00:00"}
    )
    probes: list[str] = []

    async def probe(org: str, result: Any) -> None:
        probes.append(org)

    monkeypatch.setattr(anchor_reconcile, "_probe_if_due", probe)
    result = AnchorPassResult()
    for _ in range(4):
        await anchor_reconcile._org(ORG, result)
    # a cycle after the first pages every namespace from the start: two full pages and
    # the short one that ends it
    assert [p["namespaces"] for p in world["pages"]] == [None, None, None]
    cur = await anchor_reconcile.reconcile_cursor(ORG).read()
    assert cur["rest_until"] and cur["reconciled_at"] == "2026-11-01T00:00:00.000+00:00"
    assert probes == [ORG]  # the fourth turn only probes


async def test_focus_items_hold_at_most_1000_documents_and_go_when_served(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [("docs", f"doc://{i:04d}.md") for i in range(2_500)]
    await anchor_reconcile.focus(ORG, documents=keys)
    items = await code.worker_cursors(f"focus/{ORG}/d/", namespace="code_doc_anchors")
    assert sorted(len(json.loads(v)["docs"]) for v in items.values()) == [500, 1000, 1000]

    async def rows(org: str, ks: Any, **_: Any) -> list[dict[str, Any]]:
        return [_row(ns, uri) for ns, uri in ks]

    monkeypatch.setattr(documents, "reconcile_rows", rows)
    await anchor_reconcile._org(ORG, AnchorPassResult())
    served = [k for batch in world["reparsed"][:3] for k in batch]
    assert sorted(served) == keys
    assert await code.worker_cursors(f"focus/{ORG}/d/", namespace="code_doc_anchors") == {}


def test_a_wave_holds_at_most_its_count_and_32_mib_of_text() -> None:
    big = anchor_reconcile.RECONCILE_WAVE_BYTES // 2 + 1
    docs = [
        {"namespace": "docs", "source_uri": f"doc://{i}.md", "content_bytes": big} for i in range(3)
    ]
    assert [len(w) for w in anchor_reconcile._waves(docs)] == [1, 1, 1]  # type: ignore[arg-type]
    small = [{**d, "content_bytes": 1} for d in docs] * 70
    sizes = [len(w) for w in anchor_reconcile._waves(small)]  # type: ignore[arg-type]
    assert sizes == [100, 100, 10]  # WAVE_MAX documents a wave


async def test_a_plan_that_fails_is_noted_on_the_pass_and_the_others_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {
        uri: DocumentRow(
            org=ORG,
            namespace="docs",
            source_uri=uri,
            doc_id=uri,
            content="# A\n",
            version=1,
            ingested_at=datetime(2026, 11, 2),
            actor="human:ada",
            revision=1,
        )
        for uri in ("doc://bad.md", "doc://ok.md")
    }

    @contextlib.asynccontextmanager
    async def claimed(org: str, keys: Any) -> Any:
        yield sorted(keys)

    async def get_many(org: str, ns: str, uris: list[str], **_: Any) -> list[Any]:
        return [stored[u] for u in uris]

    async def plan(row: Any, at: Any) -> Any:
        if row.source_uri == "doc://bad.md":
            raise RuntimeError("did not parse")
        return SimpleNamespace(marks=SimpleNamespace(cleared={}))

    written: list[Any] = []
    noted: list[str] = []

    async def write_plans(plans: list[Any]) -> None:
        written.extend(plans)

    monkeypatch.setattr(mark_writes, "claimed_wave", claimed)
    monkeypatch.setattr(documents, "get_many_by_uris", get_many)
    monkeypatch.setattr(anchor_reconcile, "_plan", plan)
    monkeypatch.setattr(anchoring, "write_plans", write_plans)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    result = AnchorPassResult()
    wave = [_row("docs", "doc://bad.md"), _row("docs", "doc://ok.md")]
    assert await anchor_reconcile._wave(ORG, wave, result) == 1  # type: ignore[arg-type]
    assert (len(written), result.reparsed) == (1, 1)
    assert result.errors == [f"reconcile {ORG}/docs/doc://bad.md: did not parse"]
    assert noted == [f"{ORG}:reconcile"]


def test_the_reconcile_closes_a_text_change_through_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A text change no write's effects saw closes its parts in its writer's name, with
    channel `worker`."""
    seen: dict[str, Any] = {}

    async def plan(row: Any, **kw: Any) -> str:
        seen.update(kw)
        return "plan"

    monkeypatch.setattr(anchoring, "plan_revision", plan)
    row = DocumentRow(
        org=ORG,
        namespace="docs",
        source_uri="doc://a.md",
        doc_id="d",
        content="# A\n",
        version=1,
        ingested_at=datetime(2026, 11, 2),
        actor="human:ada",
        revision=4,
    )
    assert asyncio.run(anchor_reconcile._plan(row, datetime(2026, 11, 2))) == "plan"
    close = seen["close"]
    assert (close.by, close.by_kind, close.channel, close.revision) == (
        "human:ada",
        "person",
        "worker",
        4,
    )


def _deleted_row() -> Any:
    from server.knowledge.store.documents import DocumentRow

    return DocumentRow(
        org=ORG,
        namespace="docs",
        source_uri="doc://gone.md",
        doc_id="d",
        content="# Gone\n",
        version=2,
        ingested_at=datetime(2026, 11, 2),
        actor="agent:bot",
        revision=3,
        superseded_at=datetime(2026, 11, 2, 9),
    )


def test_a_deleted_document_closes_its_marks_document_deleted_through_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete no write's effects saw (an N-1 delete, a crash) closes the document's
    marks `document_deleted` in its last writer's name, with channel `worker`."""
    seen: dict[str, Any] = {}

    async def delete_plan(org: str, ns: str, uri: str, **kw: Any) -> str:
        seen.update(kw, address=(org, ns, uri))
        return "plan"

    monkeypatch.setattr(anchoring, "delete_plan", delete_plan)
    at = datetime(2026, 11, 2, 10)
    assert asyncio.run(anchor_reconcile._plan(_deleted_row(), at)) == "plan"
    close = seen["close"]
    assert seen["address"] == (ORG, "docs", "doc://gone.md") and seen["writer"] == "agent:bot"
    assert (close.how, close.by, close.by_kind, close.channel, close.at) == (
        "document_deleted",
        "agent:bot",
        "agent",
        "worker",
        at,
    )


async def test_rows_pick_a_live_document_behind_and_a_deleted_one_whose_record_lives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import document_parses

    def rec(uri: str, **kw: Any) -> dict[str, Any]:
        return {
            "namespace": "docs",
            "source_uri": uri,
            "content_sha256": "h",
            "doc_version": 1,
            "revision": 1,
            "parse_version": anchor_reconcile.anchor_grammar.PARSE_VERSION,
            "rules_digest": "",
            "inputs_sha256": anchor_reconcile.anchor_grammar.row_inputs([]),
            "repo_ids": [],
            "scope_via": "none",
            "scope_ref": "",
            "tombstoned_at": None,
        } | kw

    current = {
        ("docs", "doc://same.md"): rec("doc://same.md"),
        ("docs", "doc://edited.md"): rec("doc://edited.md", content_sha256="old"),
        ("docs", "doc://gone.md"): rec("doc://gone.md"),
        ("docs", "doc://closed.md"): rec("doc://closed.md", tombstoned_at=datetime(2026, 11, 1)),
    }

    async def currency(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return current

    async def digest(org: str, repo_ids: Any) -> str:
        return ""

    waves: list[list[str]] = []

    async def wave(org: str, docs: Any, result: Any) -> int:
        waves.append([d["source_uri"] for d in docs])
        return len(docs)

    monkeypatch.setattr(document_parses, "currency", currency)
    monkeypatch.setattr(anchor_reconcile.anchoring, "rules_digest", digest)
    monkeypatch.setattr(anchor_reconcile, "_wave", wave)

    def doc(uri: str, deleted: bool = False) -> dict[str, Any]:
        gone = datetime(2026, 11, 2) if deleted else None
        return _row("docs", uri) | {
            "version": 1,
            "content_sha256": "h",
            "tags": [],
            "superseded_at": gone,
        }

    rows = [
        doc("doc://closed.md", deleted=True),
        doc("doc://edited.md"),
        doc("doc://gone.md", deleted=True),
        doc("doc://new.md"),
        doc("doc://same.md"),
    ]
    await anchor_reconcile._reconcile_rows(ORG, rows, AnchorPassResult())  # type: ignore[arg-type]
    assert waves == [["doc://edited.md", "doc://gone.md", "doc://new.md"]]


async def test_a_loom_repo_name_configured_later_is_rescoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record scoped by a `loom-repo:` name no repository held at its parse is behind
    once the registry holds the name; an unread registry fails the read, never reads as
    an unknown name."""
    from server.code.domain.index.repos import RegistryUnread

    known: dict[str, str] = {}

    def frontmatter_repo_id(org: str, ref: str) -> str:
        if "unread" in known:
            raise RegistryUnread("not read yet")
        return known.get(ref, "")

    async def digest(org: str, repo_ids: Any) -> str:
        return ""

    monkeypatch.setattr(anchor_reconcile.anchoring, "frontmatter_repo_id", frontmatter_repo_id)
    monkeypatch.setattr(anchor_reconcile.anchoring, "rules_digest", digest)
    cur: Any = {
        "content_sha256": "h",
        "doc_version": 1,
        "parse_version": anchor_reconcile.anchor_grammar.PARSE_VERSION,
        "rules_digest": "",
        "inputs_sha256": anchor_reconcile.anchor_grammar.row_inputs([]),
        "repo_ids": [],
        "scope_via": "frontmatter",
        "scope_ref": "acme/widgets",
        "tombstoned_at": None,
    }
    doc: Any = {"content_sha256": "h", "version": 1, "tags": []}
    rules = anchor_reconcile._Rules(ORG)
    assert await anchor_reconcile.needs(ORG, cur, doc, rules) is False
    known["acme/widgets"] = "0123456789"
    assert await anchor_reconcile.needs(ORG, cur, doc, rules) is True
    assert (
        await anchor_reconcile.needs(ORG, cur | {"repo_ids": ["0123456789"]}, doc, rules) is False
    )
    known["unread"] = ""
    with pytest.raises(RegistryUnread):
        await anchor_reconcile.needs(ORG, cur, doc, rules)


async def test_the_probe_repairs_a_write_a_crash_cut_while_the_org_rests(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resting org's probe reads the documents written past its watermark and re-parses
    those behind; it runs again only PROBE_EVERY_S later."""
    written = [("docs", "doc://crashed.md", 7), ("docs", "doc://crashed.md", 8)]
    asked: list[int] = []

    async def written_since(org: str, version: int, *, limit: int, **_: Any) -> list[Any]:
        asked.append(version)
        return [w for w in written if w[2] > version]

    async def rows(org: str, ks: Any, **_: Any) -> list[dict[str, Any]]:
        return [_row(ns, uri) for ns, uri in ks]

    monkeypatch.setattr(documents, "written_since", written_since)
    monkeypatch.setattr(documents, "reconcile_rows", rows)
    await anchor_reconcile.reconcile_cursor(ORG).write(
        {
            "after": None,
            "reconciled_at": "2026-11-01T00:00:00.000+00:00",
            "rest_until": "2999-01-01T00:00:00.000+00:00",
        }
    )
    await anchor_reconcile._org(ORG, AnchorPassResult())
    await anchor_reconcile._org(ORG, AnchorPassResult())
    assert world["reparsed"] == [[("docs", "doc://crashed.md")]]
    assert world["pages"] == []  # a resting org pages nothing
    assert asked == [0]
    mark = json.loads(world["cursors"].values[f"watermark/{ORG}"])
    assert mark["version"] > 0 and mark["probed_at"]


async def test_focus_names_only_live_documents_with_live_only(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    heads_read: list[str] = []

    async def heads(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        heads_read.append(ns)
        return {u: object() for u in uris if "live" in u}

    monkeypatch.setattr(documents, "document_heads", heads)
    keys = [("docs", "doc://live-1.md"), ("docs", "doc://erased.md"), ("notes", "doc://live-2.md")]
    await anchor_reconcile.focus(ORG, documents=keys, live_only=True)
    (item,) = (await code.worker_cursors(f"focus/{ORG}/d/", namespace="code_doc_anchors")).values()
    assert json.loads(item) == {"docs": [["docs", "doc://live-1.md"], ["notes", "doc://live-2.md"]]}
    assert sorted(heads_read) == ["docs", "notes"]  # one heads read per namespace


async def test_focus_writes_nothing_with_the_worker_off(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the worker off nothing reads a focus item, so none is written: the reconcile's
    cycles parse what is behind once it is on."""
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    await anchor_reconcile.focus(ORG, documents=[("docs", "doc://a.md")])
    assert world["cursors"].values == {}
