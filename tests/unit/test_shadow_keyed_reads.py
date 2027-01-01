"""A read at a document's or a memory's stored address judges a row of a derived shadow
(`naming.shadow_of`) under the label scope of the shadow's target, and a side table read
beside the documents matches them by namespace and address, run as real SQL on
clickhouse-local.

A scope built for the shadow's own name loads none of its label sets, since the loader
skips reserved names, and renders the plain filter that admits every row of the shadow.
The hits a search admitted, a document set's members, a listing's page and a grep's hit
keys are read again by their stored address: a row rewritten at such an address under a
label set the reader does not hold, or one whose set the reader lost since a page was
parked, must answer as missing.

A defect these fail on: a keyed read that takes the stored shadow name as its scope's
target, so it serves a hidden row's title, link, tags, chunk count, chunk text or grep text
(`documents.page_documents`, `set_members`, `list_rows_at`, `admitted_at`,
`source_candidates.chunks`, `document_grep.grep_texts`), or a memory head
(`code_links.heads_by_identity`, `served_heads`); a memory head read that serves a version
an open publication request names, or leaves out the reader's own head of a set it reads on
its own rows alone; a derived-from listing or a parse report that matches a link or a parse
record to a live document by its address alone, so a hidden document's edges, record,
warnings or section headings show under a readable document of the other name at the same
address, or an address live under both names counts twice (`document_links.derived_sources`,
`document_parses.parse_coverage`, `over_budget`, `warned`, a hashless record current by
version included), or a same-text read that counts a hidden document's record or lists one
address's place twice (`identical_bodies`); a near-duplicate rule that keeps a readable
document out by the check-off switch or frontmatter of a document of the other name at its
address, or by the switch or the frontmatter record of a version the reader does not read
(`near_duplicates.section_counts`); and a keyed read that serves shadow rows when the label
sets could not be read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import is_reserved_name, shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.domain.check_rules import BYTES_SINCE_PARSE_VERSION as BYTES
from server.knowledge.domain.check_rules import LINKS_SINCE_PARSE_VERSION as LINKS
from server.knowledge.store import (
    document_grep,
    document_links,
    document_parses,
    documents,
    near_duplicates,
    source_candidates,
)
from server.knowledge.store.document_grep import GrepKey
from server.memory.store import code_links
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
SET, OTHER = 7, 8  # the shadow's label set the reader holds, and one it does not
ENTRY = "finance#0:default_label"  # a removal entry the reader does not hold
MODEL = "m1"


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, ...] | None]]:
    """A loader that, as the installed one does, reads the label sets of each named
    target's shadow (the reader holds `SET`) and of no reserved name, and hides the
    target's rows that carry `ENTRY`; the targets of every scope asked."""
    calls: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        calls.append(targets)
        named = [t for t in targets or () if not is_reserved_name(t)]
        return LabelScope(
            targets=targets,
            shadows={shadow_of(t): (SET,) for t in named},
            unheld={t: (ENTRY,) for t in named},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    yield calls


def _doc(
    uri: str,
    *,
    ns: str = SHADOW,
    label: int = SET,
    version: int = 1,
    title: str = "",
    content: str = "text",
    sha: str = "",
    removed: tuple[str, ...] = (),
    check_off: int = 0,
) -> str:
    metadata = json.dumps({"source_link": f"https://example.com/{title}"})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags,"
        " metadata, version, revision, content_sha256, label_set_id, reach_removed,"
        f" check_off) VALUES ('{ORG}', '{ns}', '{uri}', '{title}', '{content}', ['{title}'],"
        f" '{metadata}', {version}, 1, '{sha}', {label}, {list(removed)!r}, {check_off})"
    )


def _chunk(uri: str, *, ns: str = SHADOW, label: int = SET, version: int = 1, idx: int = 0) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx,"
        " content, tags, chunk_metadata, doc_version, embedding_dim, embedding, label_set_id)"
        f" VALUES ('{ORG}', '{ns}', '{MODEL}', '{uri}', {idx}, 'chunk of {uri} v{version}',"
        f" [], '{{\"revision\": 1}}', {version}, 3, [0.1, 0.2, 0.3], {label})"
    )


# `u.md` in the shadow was rewritten under a set the reader does not hold after a search
# admitted its first version; `kept.md` in the shadow and `own.md` in the target are
# readable.
REWRITTEN = (
    _doc("u.md", title="first"),
    _doc("u.md", label=OTHER, version=2, title="second", content="secret"),
)
READABLE = (_doc("kept.md", title="kept"), _doc("own.md", ns=NS, title="own"))
ADDRESSES = [(SHADOW, "u.md"), (SHADOW, "kept.md"), (NS, "own.md")]


def _documents_ch(*rows: str) -> LocalCH:
    return LocalCH(
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        *REWRITTEN,
        *READABLE,
        *rows,
    )


@pytest.mark.page_documents
async def test_a_page_of_hits_reads_a_shadow_row_under_its_targets_scope(
    asked: list[tuple[str, ...] | None],
) -> None:
    rows = await documents.page_documents(ORG, ADDRESSES, ch=_documents_ch())  # type: ignore[arg-type]
    assert sorted((r["namespace"], r["source_uri"], r["title"]) for r in rows) == [
        (NS, "own.md", "own"),
        (SHADOW, "kept.md", "kept"),
    ]
    assert asked == [(NS,)]


async def test_a_sets_members_read_a_shadow_row_under_its_targets_scope(
    asked: list[tuple[str, ...] | None],
) -> None:
    rows = await documents.set_members(ORG, ADDRESSES, ch=_documents_ch())  # type: ignore[arg-type]
    assert sorted((r["namespace"], r["source_uri"], r["title"]) for r in rows) == [
        (NS, "own.md", "own"),
        (SHADOW, "kept.md", "kept"),
    ]
    assert asked == [(NS,)]


async def test_listed_rows_and_their_chunk_counts_judge_a_shadow_row_under_its_target(
    asked: list[tuple[str, ...] | None],
) -> None:
    """The rewrite's chunks of `kept.md` land before its document row: the count holds the
    readable version's chunks alone."""
    ch = _documents_ch(
        _chunk("kept.md", idx=0),
        _chunk("kept.md", idx=1),
        *(_chunk("kept.md", label=OTHER, version=2, idx=i) for i in range(3)),
        _chunk("own.md", ns=NS),
    )
    rows = await documents.list_rows_at(ORG, ADDRESSES, ch=ch)  # type: ignore[arg-type]
    assert sorted((r["namespace"], r["source_uri"], r["chunk_count"]) for r in rows) == [
        (NS, "own.md", 1),
        (SHADOW, "kept.md", 2),
    ]
    shown = await documents.admitted_at(ORG, ADDRESSES, ch=ch)  # type: ignore[arg-type]
    assert shown == {(SHADOW, "kept.md"), (NS, "own.md")}
    assert set(asked) == {(NS,)}


async def test_chunks_at_admitted_keys_judge_a_shadow_chunk_under_its_target(
    asked: list[tuple[str, ...] | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parked page's keys are read again in a later request: a chunk of a set the reader
    no longer holds is neither served nor proved."""
    ch = LocalCH(
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("u.md", label=OTHER),
        _chunk("kept.md"),
        _chunk("own.md", ns=NS),
    )
    monkeypatch.setattr(source_candidates, "get_client", lambda: ch)
    keys = [(SHADOW, "u.md", 0, 1, 1), (SHADOW, "kept.md", 0, 1, 1), (NS, "own.md", 0, 1, 1)]
    rows = await source_candidates.chunks(ORG, MODEL, keys)
    assert sorted((r["namespace"], r["source_uri"], r["content"]) for r in rows) == [
        (NS, "own.md", "chunk of own.md v1"),
        (SHADOW, "kept.md", "chunk of kept.md v1"),
    ]
    assert sorted(await source_candidates.chunk_keys(ORG, MODEL, keys)) == sorted(keys[1:])
    assert set(asked) == {(NS,)}


@pytest.mark.page_documents
async def test_a_page_whose_label_sets_went_unread_serves_no_shadow_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Label state that cannot be read fails closed: the target's own rows alone."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows_unread=True)

    monkeypatch.setattr(label_scope, "_loader", load)
    rows = await documents.page_documents(ORG, ADDRESSES, ch=_documents_ch())  # type: ignore[arg-type]
    assert [(r["namespace"], r["source_uri"]) for r in rows] == [(NS, "own.md")]


async def test_a_greps_hit_text_judges_a_shadow_row_under_its_target(
    asked: list[tuple[str, ...] | None],
) -> None:
    keys = [GrepKey(ns, uri) for ns, uri in ADDRESSES]
    texts = await document_grep.grep_texts(ORG, keys, bytes_max=None, ch=_documents_ch())  # type: ignore[arg-type]
    assert sorted(texts) == [GrepKey(NS, "own.md"), GrepKey(SHADOW, "kept.md")]
    assert "secret" not in {text for _, text in texts.values()}
    assert asked == [(NS,)]


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, *(ddl(t) for t in ("documents", "document_parses", "document_links")))


async def _edge(ch: KeptCH, ns: str, uri: str, edge: str) -> None:
    await ch.execute(
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        " declared_by, state, target_key, version) VALUES"
        f" ('{ORG}', '{ns}', '{uri}', 'derived_from', '{edge}', 'field', 'deleted', 5, 1)"
    )


async def test_derived_sources_list_only_the_edges_of_a_document_the_reader_reads(
    kept: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    """`a.md` is readable in the target and hidden in the shadow; `b.md` is hidden in the
    target by a removal and readable in the shadow: each address lists only the readable
    document's edges."""
    await kept.execute(_doc("a.md", ns=NS))
    await kept.execute(_doc("a.md", label=OTHER))
    await kept.execute(_doc("b.md", ns=NS, removed=(ENTRY,)))
    await kept.execute(_doc("b.md"))
    edges = {
        (NS, "a.md"): "00000000-0000-4000-8000-000000000001",
        (SHADOW, "a.md"): "00000000-0000-4000-8000-000000000002",
        (NS, "b.md"): "00000000-0000-4000-8000-000000000003",
        (SHADOW, "b.md"): "00000000-0000-4000-8000-000000000004",
    }
    for (ns, uri), edge in edges.items():
        await _edge(kept, ns, uri, edge)
    found = await document_links.derived_sources(ORG, NS, after=None, limit=10, ch=kept)
    assert [(e["source_uri"], e["edge_id"]) for e in found] == [
        ("a.md", edges[(NS, "a.md")]),
        ("b.md", edges[(SHADOW, "b.md")]),
    ]


async def _parse(
    ch: KeptCH,
    ns: str,
    uri: str,
    *,
    sha: str,
    warnings: list[dict[str, str]] | None = None,
    big: bool = False,
    fm_check: int = -1,
) -> None:
    sections = [("k1", ["Guide", "Private heading"], 0, 2, 0, 10, "h", "", "", "")]
    await ch.execute(
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, parse_version, anchor_warnings, sections, content_bytes,"
        " section_bytes, fm_check, version) VALUES"
        f" ('{ORG}', '{ns}', '{uri}', 1, '{sha}', {max(LINKS, BYTES)},"
        f" '{json.dumps(warnings or [])}', {sections if big else []},"
        f" {900 if big else 10}, {[600] if big else []}, {fm_check}, 1)"
    )


WARNING = [{"code": "bad_syntax", "declared": "x", "channel": "", "section": "", "detail": ""}]


@pytest.fixture
async def parsed(kept: KeptCH) -> KeptCH:
    """`a.md` is live and parsed under both names: its target record warns and its shadow
    record is over the budgets. `h.md` is readable in the target and never parsed there;
    its hidden shadow document holds the same text, and its record warns and is over the
    budgets. `v.md` is the same, its documents and its record stored without a hash, so the
    record is current by version: the hidden shadow record is at the readable target
    document's version."""
    await kept.execute(_doc("a.md", ns=NS, sha="a"))
    await _parse(kept, NS, "a.md", sha="a", warnings=WARNING)
    await kept.execute(_doc("a.md", sha="a2"))
    await _parse(kept, SHADOW, "a.md", sha="a2", big=True)
    for uri, sha in (("h.md", "h"), ("v.md", "")):
        await kept.execute(_doc(uri, ns=NS, sha=sha))
        await kept.execute(_doc(uri, label=OTHER, sha=sha))
        await _parse(kept, SHADOW, uri, sha=sha, warnings=WARNING, big=True)
    return kept


async def test_the_parse_coverage_counts_each_live_document_once_by_its_own_record(
    parsed: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    coverage = await document_parses.parse_coverage(
        ORG,
        NS,
        links_since=LINKS,
        bytes_since=BYTES,
        ch=parsed,
    )
    assert coverage == {
        "live": 4,
        "unparsed": 2,
        "before_links": 0,
        "links_cut": 0,
        "before_bytes": 0,
    }


async def test_the_warnings_are_those_of_a_record_of_a_document_the_reader_reads(
    parsed: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    warned = await document_parses.warned(ORG, NS, after_uri="", limit=10, ch=parsed)
    assert warned == [(NS, "a.md", json.dumps(WARNING))]


async def test_the_budget_read_reads_no_record_of_a_hidden_document(
    parsed: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    over = await document_parses.over_budget(
        ORG,
        NS,
        bytes_since=BYTES,
        document_bytes=800,
        section_bytes=400,
        after_uri="",
        limit=10,
        ch=parsed,
    )
    assert [(r["source_uri"], r["big_paths"]) for r in over] == [
        ("a.md", [["Guide", "Private heading"]])
    ]


async def test_the_near_duplicate_rule_keeps_out_only_documents_the_reader_reads_kept_out(
    tmp_path: Path, asked: list[tuple[str, ...] | None]
) -> None:
    """The check-off switch of a document is its own: a hidden shadow document at `x.md`
    kept out of the checks, and a record at `z.md` kept out by its frontmatter under the
    shadow, keep the readable target documents at those addresses in the rule. A readable
    target document kept out by its switch (`y.md`) or its record (`w.md`) stays out. The
    switch and the record are read under the label condition: the shadow's `c.md`, rewritten
    under a set the reader does not hold with the switch on, keeps its readable first
    version's chunk in, and so does `f.md`, rewritten under that set with a record current
    for the hidden version that keeps it out by its frontmatter."""
    ch = KeptCH(
        tmp_path,
        *(ddl(t) for t in ("documents", "document_parses", "chunks", "chunk_supersessions")),
    )
    for uri in ("w.md", "x.md", "y.md", "z.md"):
        await ch.execute(_doc(uri, ns=NS, check_off=int(uri == "y.md")))
        await ch.execute(_chunk(uri, ns=NS))
    await ch.execute(_doc("x.md", label=OTHER, check_off=1))
    await _parse(ch, NS, "w.md", sha="", fm_check=0)
    await _parse(ch, SHADOW, "z.md", sha="", fm_check=0)
    await ch.execute(_doc("c.md"))
    await ch.execute(_chunk("c.md"))
    await ch.execute(_doc("c.md", label=OTHER, version=2, check_off=1))
    await ch.execute(_doc("f.md", sha="f1"))
    await ch.execute(_chunk("f.md"))
    await ch.execute(_doc("f.md", label=OTHER, version=2, sha="f2"))
    await _parse(ch, SHADOW, "f.md", sha="f2", fm_check=0)
    counts = await near_duplicates.section_counts(ORG, NS, model=MODEL, ch=ch)
    assert [c["source_uri"] for c in counts] == ["c.md", "f.md", "x.md", "z.md"]


async def test_the_same_text_read_counts_readable_documents_by_address(
    kept: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    """`same.md` is live and readable under both names and both records hold one section
    text, which counts once and takes one place, named with the target: one address.
    `other.md` holds it too, so two documents share it. The hidden shadow document at
    `x.md`, whose record holds it as well, adds neither a document nor a place."""
    await kept.execute(_doc("same.md", ns=NS, sha="s"))
    await _parse(kept, NS, "same.md", sha="s", big=True)
    await kept.execute(_doc("same.md", sha="s2"))
    await _parse(kept, SHADOW, "same.md", sha="s2", big=True)
    await kept.execute(_doc("other.md", ns=NS, sha="o"))
    await _parse(kept, NS, "other.md", sha="o", big=True)
    await kept.execute(_doc("x.md", ns=NS, sha="x"))
    await kept.execute(_doc("x.md", label=OTHER, sha="x"))
    await _parse(kept, SHADOW, "x.md", sha="x", big=True)
    bodies, cut = await document_parses.identical_bodies(ORG, NS, min_chars=5, ch=kept)
    assert not cut
    assert [(b["body_sha256"], b["documents"], b["places"]) for b in bodies] == [
        ("h", 2, [("other.md", "k1", NS), ("same.md", "k1", NS)])
    ]


async def test_a_same_text_place_names_the_namespace_whose_record_holds_it(
    kept: KeptCH, asked: list[tuple[str, ...] | None]
) -> None:
    """A readable document stored only in the shadow (`kept.md`) takes its place with the
    shadow, whose record holds the text, and `own.md` in the target with the target, so
    the report names each place from the record that holds it."""
    await kept.execute(_doc("kept.md", sha="k"))
    await _parse(kept, SHADOW, "kept.md", sha="k", big=True)
    await kept.execute(_doc("own.md", ns=NS, sha="o"))
    await _parse(kept, NS, "own.md", sha="o", big=True)
    bodies, _ = await document_parses.identical_bodies(ORG, NS, min_chars=5, ch=kept)
    assert [b["places"] for b in bodies] == [[("kept.md", "k1", SHADOW), ("own.md", "k1", NS)]]


MINE, OWN_SET = "sa:me", 9  # the reader, and a set it reads on the rows it wrote alone
HEADS = {  # key -> (memory_id, label set, writer, content hash)
    "k1": ("00000000-0000-4000-8000-00000000000a", SET, "sa:other", "a" * 64),
    "k2": ("00000000-0000-4000-8000-00000000000b", OTHER, "sa:other", "b" * 64),
    "k3": ("00000000-0000-4000-8000-00000000000c", OWN_SET, MINE, "c" * 64),
    "k4": ("00000000-0000-4000-8000-00000000000d", OWN_SET, "sa:other", "d" * 64),
}


def _memory(key: str) -> str:
    mid, label, actor, sha = HEADS[key]
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, status, label_set_id, actor, content_sha256, version) VALUES"
        f" ('{ORG}', '{SHADOW}', 'a', '-', '-', '{key}', '{mid}', '\"text of {key}\"',"
        f" 'active', {label}, '{actor}', '{sha}', 1)"
    )


async def test_a_memory_head_read_by_its_shadow_identity_is_read_under_its_targets_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads a code read's lessons and an instructions plan read by a shadow memory's
    identity, and the served heads read by an identity, keep a head of the shadow under a
    label set the reader holds (`k1`) and its own head under a set it reads on its own rows
    alone (`k3`). A head of a set it does not hold stays out though an open publication
    request names its version (`k2`), as does another writer's head of the own-rows set
    (`k4`)."""
    requested_id, label, _, sha = HEADS["k2"]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == (NS,)
        return LabelScope(
            targets=targets,
            shadows={SHADOW: (SET,)},
            own_only={SHADOW: frozenset({OWN_SET})},
            own_actor=MINE,
            requested={SHADOW: (RequestedRow(requested_id, label, sha, NS),)},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = LocalCH(ddl("memory"), *(_memory(k) for k in HEADS))
    linked = [(SHADOW, "a", "-", "-", k, mid) for k, (mid, *_) in HEADS.items()]
    heads = await code_links.heads_by_identity(ORG, linked, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    assert sorted(h["memory_key"] for h in heads) == ["k1", "k3"]
    idents = [ident[:5] for ident in linked]
    served = await code_links.served_heads(ORG, idents, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    assert sorted(h["memory_key"] for h in served) == ["k1", "k3"]
