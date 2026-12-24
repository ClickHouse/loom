"""The re-derivation's state read on clickhouse-local, over the production state table
(`server.knowledge.store.item_derive.read_states`): each source's newest state and control
row and each org's own alias row, every detail decoded, a state's without its failure
entries and with its first address to try again alone, and no namespace's alias or alias
repair row; a page's keyed read of the rows it names. The repair's check for a live item
behind on one class alone (`behind_on_alone`) reads the newest document and record.

A defect these fail on: a pass that reads every state's failure entries and whole retry
list, a detail decoded into other values or types than were written, an older version of
a row, or a namespace's alias or alias repair row in the pass's read; a check that finds
an item behind on another class too, a deleted item, another source's or a record of
another revision. Skips without the clickhouse binary."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.item_derive import AliasOrgRow, Control, DeriveState, Phase
from server.knowledge.domain.sources import (
    DERIVE_ALIAS_REPAIR_KEY,
    DERIVE_ALIASES_KEY,
    SYNC_WORKER_ACTOR,
)
from server.knowledge.store.item_derive import behind_on_alone, read_keyed, read_states
from server.knowledge.store.sources import write_backfill_state
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.item_link_rows import derivation

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "docs-ns"


async def test_the_pass_reads_each_state_without_its_failure_entries(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    state = DeriveState(
        "id-docs",
        Phase.BACKFILL,
        profile_version=3,
        target_digest="links=ab;keys=cd",
        cursor="kb://b",
        done=2,
        total=9,
        unprocessed={"too_large": 1},
        failures={"kb://a@1": 2},
        retry=["kb://a", "kb://c"],
        checked_at=12.5,
    )
    control = Control("id-docs", "cancel", 3, "user:ada", 40.25)
    org_row = AliasOrgRow(checked_at=5.0, repair_from="ns3").stored()
    await write_backfill_state(ORG, NS, "item_derive:docs", replace(state, done=1).stored(), ch=ch)
    await write_backfill_state(ORG, NS, "item_derive:docs", state.stored(), ch=ch)
    await write_backfill_state(ORG, NS, "item_derive_control:docs", control.stored(), ch=ch)
    await write_backfill_state(ORG, "", DERIVE_ALIASES_KEY, org_row, ch=ch)
    await write_backfill_state(ORG, NS, DERIVE_ALIASES_KEY, {"cursor": "kb://x"}, ch=ch)
    await write_backfill_state(ORG, NS, DERIVE_ALIAS_REPAIR_KEY, {"after": "kb://r"}, ch=ch)
    await write_backfill_state(ORG, NS, "turn_backfill:docs", {"cursor": "kb://y"}, ch=ch)
    read = {
        (r["org"], r["namespace"], r["state_key"]): r["detail"] for r in await read_states(ch=ch)
    }
    assert set(read) == {
        (ORG, NS, "item_derive:docs"),
        (ORG, NS, "item_derive_control:docs"),
        (ORG, "", DERIVE_ALIASES_KEY),
    }
    assert DeriveState.of(read[(ORG, NS, "item_derive:docs")], "id-docs") == replace(
        state, failures={}, retry=["kb://a"]
    )
    assert Control.of(read[(ORG, NS, "item_derive_control:docs")], "id-docs") == control
    assert read[(ORG, "", DERIVE_ALIASES_KEY)] == {**org_row, "retry": []}
    # A page's keyed read: the newest version of each row asked that exists, whole.
    keyed = await read_keyed(
        ORG, [(NS, "item_derive:docs"), ("", DERIVE_ALIASES_KEY), (NS, "item_derive:gone")], ch=ch
    )
    assert keyed == {(NS, "item_derive:docs"): state.stored(), ("", DERIVE_ALIASES_KEY): org_row}


async def test_the_repair_check_finds_a_live_item_behind_on_the_text_part_alone(
    tmp_path: Path,
) -> None:
    """A live copy of the source whose newest record, at its revision, reads `current`
    and holds every other part of the target but not `text=served` is found; one whose
    record holds the part at its newest version, is behind on another class too, holds a
    part of a class the target digests to '', is pending or of another revision is not,
    and neither is a deleted copy, another source's, another writer's or a record with
    no copy."""
    ch = item_link_rows.kept(tmp_path, ddl("documents"))
    tag = "source:docs"
    wanted = {"links": "a1", "keys": "", "text": "served"}

    def doc(uri: str, *, revision: int = 1, version: int = 1, **kw: Any) -> dict[str, Any]:
        row = {"tags": [tag], "actor": SYNC_WORKER_ACTOR, "superseded_at": None} | kw
        return {
            "org": item_link_rows.ORG,
            "namespace": NS,
            "source_uri": uri,
            "content": "text",
            "version": version,
            "revision": revision,
            **row,
        }

    def record(uri: str, digest: str, **kw: Any) -> dict[str, Any]:
        return {**derivation(uri, ns=NS, source_name="docs", **kw), "profile_digest": digest}

    async def found() -> bool:
        return await behind_on_alone(item_link_rows.ORG, NS, tag, wanted, "text", ch=ch)

    await item_link_rows.insert(
        ch,
        "loom.documents",
        [
            *(doc(f"kb://{c}") for c in "abcdefg"),
            doc("kb://e", revision=2, version=2),
            doc("kb://g", version=2, superseded_at="2026-12-01 12:00:00"),
            doc("kb://h", tags=["source:other"]),
            doc("kb://i", actor="human:ada"),
        ],
    )
    await item_link_rows.insert(
        ch,
        "loom.item_derivations",
        [
            record("kb://a", "links=a1;text=served"),
            record("kb://b", "links=a1", version=1),
            record("kb://b", "links=a1;text=served", version=2),
            record("kb://c", "links=a0"),
            record("kb://d", "links=a1", state="pending"),
            record("kb://e", "links=a1"),  # its copy is at revision 2
            record("kb://f", "keys=k1;links=a1"),
            record("kb://g", "links=a1"),
            record("kb://h", "links=a1"),
            record("kb://i", "links=a1"),
            record("kb://j", "links=a1"),
        ],
    )
    assert not await found()
    await item_link_rows.insert(
        ch, "loom.item_derivations", [record("kb://b", "links=a1", version=3)]
    )
    assert await found()
