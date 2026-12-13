"""Document writes record their sections and anchors: the parse record and the anchor
rows a write stores are read back from ClickHouse and through `knowledge.outline`, field
by field; a write answers its `anchor_warnings` and `knowledge.list` counts them; a
metadata-only write stores no parse record; a delete tombstones both."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.knowledge.domain.anchor_grammar import (  # noqa: E402
    PARSE_VERSION,
    AnchorRules,
    anchor_key,
    row_inputs,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, keyed, to_record  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kanchor")
REPO = "0a1b2c3d4e"  # a repository no deployment configures
TEXT = (
    "---\npaths: [src/billing.py, '!src/secret.py']\nowner: ada\nreplaces: doc://old.md\n---\n"
    "# Guide\n\nIntro.\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
    "Call `charge_card`.\n"
)
NEGATION = {
    "code": "bad_syntax",
    "declared": "!src/secret.py",
    "channel": "frontmatter",
    "section": "",
    "detail": "negation",
}
UNKNOWN = {
    "code": "repository_unknown",
    "declared": f"repo:{REPO}",
    "channel": "",
    "section": "",
    "detail": "tag",
}


def _ns() -> str:
    return f"ka-{uuid.uuid4().hex[:8]}"


def _rows(ch_client: Any, table: str, ns: str, uri: str) -> list[dict[str, Any]]:
    result = ch_client.query(
        f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND source_uri = {uri:String} ORDER BY ALL",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    )
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def _document(ch_client: Any, ns: str, uri: str) -> dict[str, Any]:
    rows = _rows(ch_client, "loom.documents", ns, uri)
    return max(rows, key=lambda r: r["version"])


async def _add(a: Any, uri: str, text: str = TEXT, **fields: Any) -> dict[str, Any]:
    body = {"source_uri": uri, "content": text, "title": "Guide", **fields}
    return await a.call("knowledge.add", body)


@pytest.mark.asyncio
async def test_a_write_records_its_sections_and_anchors(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://guide-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await _add(a, uri, tags=[f"repo:{REPO}"])
        outline = await a.call("knowledge.outline", {"source_uri": uri})
        listed = await a.call("knowledge.list", {})
    assert out["anchor_warnings"] == [NEGATION, UNKNOWN]

    doc = _document(ch_client, ns, uri)
    sections = keyed(uri, TEXT, [])
    guide, billing = (s for s in sections if s.path)
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert rec == {
        "org": ORG,
        "namespace": ns,
        "source_uri": uri,
        "agent": "w",
        "user_id": doc["user_id"],
        "session_id": doc["session_id"],
        "actor": doc["actor"],
        "doc_version": doc["version"],
        "revision": 1,
        "content_sha256": doc["content_sha256"],
        "parse_version": PARSE_VERSION,
        "rules_digest": AnchorRules().digest(),
        "inputs_sha256": row_inputs([f"repo:{REPO}"]),
        "repo_ids": [REPO],
        "scope_via": "tag",
        "scope_ref": "",
        "auto_anchors": 0,
        "sections": [c._asdict() for c in to_record(sections)],
        "properties": {"owner": "ada"},
        "properties_skipped": [],
        "fm_links": [{"kind": "replaces", "address": "doc://old.md"}],
        "fm_auto_anchors": -1,
        "fm_check": -1,
        "anchor_warnings": rec["anchor_warnings"],
        "link_warnings": "[]",
        "explicit_anchors": 2,
        "parsed_at": rec["parsed_at"],
        "tombstoned_at": None,
        "version": rec["version"],
    }
    assert json.loads(rec["anchor_warnings"]) == [NEGATION, UNKNOWN]

    rows = {r["kind"]: r for r in _rows(ch_client, "loom.document_anchors", ns, uri)}
    assert set(rows) == {"file", "symbol"}
    file, symbol = rows["file"], rows["symbol"]
    for row in (file, symbol):
        assert (row["org"], row["namespace"], row["source_uri"]) == (ORG, ns, uri)
        assert (row["agent"], row["user_id"], row["session_id"], row["actor"]) == (
            "w",
            doc["user_id"],
            doc["session_id"],
            doc["actor"],
        )
        assert (row["repo_id"], row["code_namespace"], row["resolvable"]) == ("", "", 0)
        assert (row["state"], row["reason"]) == ("unresolved", "repository_unknown")
        assert (row["checked_commit"], row["anchored_commit"], row["tombstoned_at"]) == (
            "",
            "",
            None,
        )
    assert (file["anchor_key"], file["section_key"], file["section_path"]) == (
        anchor_key(DOCUMENT_KEY, "frontmatter", "src/billing.py"),
        DOCUMENT_KEY,
        [],
    )
    assert (file["channel"], file["declared_in"], file["declared"]) == (
        "frontmatter",
        "paths",
        "src/billing.py",
    )
    assert (file["path"], file["qualified_name"], file["tracks"]) == ("src/billing.py", "", 0)
    assert (symbol["anchor_key"], symbol["section_key"], symbol["section_path"]) == (
        anchor_key(billing.key, "inline", "src/billing.py#charge"),
        billing.key,
        ["Guide", "Billing"],
    )
    assert (symbol["channel"], symbol["declared_in"], symbol["section_sha256"]) == (
        "inline",
        "",
        billing.text_hash,
    )
    assert (symbol["path"], symbol["qualified_name"], symbol["tracks"]) == ("", "*", 1)

    entries = {tuple(e["path"]): e for e in outline["sections"]}
    assert (entries[("Guide",)]["section_key"], entries[("Guide",)]["address"]) == (
        guide.key,
        "Guide",
    )
    entry = entries[("Guide", "Billing")]
    assert (entry["section_key"], entry["address"], entry["section_sha256"]) == (
        billing.key,
        "Billing",
        billing.text_hash,
    )
    (served,) = entry["anchors"]
    assert (served["declared"], served["state"], served["reason"]) == (
        "src/billing.py#charge",
        "unresolved",
        "repository_unknown",
    )
    assert (served["code_details"], served["path"], served["name"]) == (False, "", "")
    assert [a["declared"] for a in outline["document_anchors"]] == ["src/billing.py"]
    assert outline["document_anchors"][0]["coverage_only"] == "file_no_names"
    assert outline["anchor_warnings"] == [NEGATION, UNKNOWN]
    assert (outline["scope_via"], outline["repositories"], outline["anchors_current"]) == (
        "tag",
        [],
        True,
    )
    (listed_doc,) = [d for d in listed["rows"] if d["source_uri"] == uri]
    assert listed_doc["anchor_warnings"] == 2


@pytest.mark.asyncio
async def test_a_metadata_write_writes_no_parse_row(control_plane_url: str, ch_client: Any) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://meta-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        (before,) = _rows(ch_client, "loom.document_parses", ns, uri)
        anchors = _rows(ch_client, "loom.document_anchors", ns, uri)
        await a.call(
            "knowledge.update_metadata",
            {"source_uri": uri, "description": "billing notes", "tags": ["team:billing"]},
        )
        (after,) = _rows(ch_client, "loom.document_parses", ns, uri)
        assert after == before
        assert _rows(ch_client, "loom.document_anchors", ns, uri) == anchors
        # a `repo:` tag changes the scope: the write parses again
        await a.call("knowledge.update_metadata", {"source_uri": uri, "tags": [f"repo:{REPO}"]})
    (scoped,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert scoped["version"] > before["version"]
    assert (scoped["scope_via"], scoped["repo_ids"]) == ("tag", [REPO])
    assert scoped["revision"] == before["revision"]


@pytest.mark.asyncio
async def test_bulk_add_answers_each_entrys_anchor_warnings(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, tag = _ns(), uuid.uuid4().hex[:6]
    entries = [
        {"source_uri": f"doc://plain-{tag}", "content": "# Plain\n\nNo anchors.\n"},
        {"source_uri": f"doc://bad-{tag}", "content": TEXT, "tags": [f"repo:{REPO}"]},
        {"source_uri": f"doc://none-{tag}", "content": "---\npaths: [src/a.py]\n---\n# A\n"},
    ]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        out = await a.call("knowledge.bulk_add", {"entries": entries})
    warnings = {o["source_uri"]: o["anchor_warnings"] for o in out["outcomes"]}
    assert warnings == {
        f"doc://plain-{tag}": [],
        f"doc://bad-{tag}": [NEGATION, UNKNOWN],
        f"doc://none-{tag}": [
            {
                "code": "no_repository_scope",
                "declared": "",
                "channel": "",
                "section": "",
                "detail": "",
            }
        ],
    }
    for e in entries:
        (rec,) = _rows(ch_client, "loom.document_parses", ns, e["source_uri"])
        assert rec["doc_version"] == _document(ch_client, ns, e["source_uri"])["version"]


@pytest.mark.asyncio
async def test_a_delete_tombstones_the_record_and_the_anchors(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns(), f"doc://gone-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _add(a, uri)
        await a.call("knowledge.delete", {"source_uri": uri})
        (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
        assert rec["tombstoned_at"] is not None
        anchors = _rows(ch_client, "loom.document_anchors", ns, uri)
        assert len(anchors) == 2 and all(r["tombstoned_at"] is not None for r in anchors)
        again = await _add(a, uri)
    assert again["anchor_warnings"] == [
        NEGATION,
        {"code": "no_repository_scope", "declared": "", "channel": "", "section": "", "detail": ""},
    ]
    (rec,) = _rows(ch_client, "loom.document_parses", ns, uri)
    assert rec["tombstoned_at"] is None and rec["revision"] == again["revision"]
    live = [
        r for r in _rows(ch_client, "loom.document_anchors", ns, uri) if r["tombstoned_at"] is None
    ]
    assert {r["reason"] for r in live} == {"no_repository_scope"}
