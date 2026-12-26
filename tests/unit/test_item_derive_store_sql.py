"""The re-derivation's state read on clickhouse-local, over the production state table
(`server.knowledge.store.item_derive.read_states`): each source's newest state and control
row and each org's own alias row, every detail decoded, a state's without its failure
entries and with its first address to try again alone, and no namespace's alias or alias
repair row; a page's keyed read of the rows it names.

A defect these fail on: a pass that reads every state's failure entries and whole retry
list, a detail decoded into other values or types than were written, an older version of
a row, or a namespace's alias or alias repair row in the pass's read. Skips without the clickhouse
binary."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from server.knowledge.domain.item_derive import AliasOrgRow, Control, DeriveState, Phase
from server.knowledge.domain.sources import DERIVE_ALIAS_REPAIR_KEY, DERIVE_ALIASES_KEY
from server.knowledge.store.item_derive import read_keyed, read_states
from server.knowledge.store.sources import write_backfill_state
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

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
