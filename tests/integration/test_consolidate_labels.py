"""A consolidation of two per-item registrations of one upstream re-points the label of the
rows a read of the retiring copy stored, in this process over HTTP (`per_item_world`).

Bot w's two rows of `eng~derived` carry `P`, a copy in `eng`'s mirror whose list names x
and l. The survivor `central` in `hub`, which x reads and l does not, holds a copy of the
same item under the same list. Both registrations hold their own credential of one tracker
workspace. The dry run answers the org admin no count of the rows a retirement leaves
unserved: such rows sit in any namespace's shadow under labels each item's list decides,
and the org holds one. The confirm retires `eng`'s registration and stores the rows' label
again with the survivor's copy in place of `P`, so the rows read for x, who reads `hub`
and is on its list, and no more for l, who does not read `hub`. The cases read the stored
rows from ClickHouse, so they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef
from server.knowledge.domain.access_list import AccessList
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from tests.fixtures.catalog import standing_body
from tests.integration import _mirrored_copy
from tests.integration._resources import grant_rows
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    ENG,
    R1,
    ROWS,
    PerItemWorld,
    email,
    per_item,
    served,
)
from tests.integration.test_repoint_items import _carried, _got

pytestmark = pytest.mark.asyncio

HUB = "hub"
OP = "knowledge.source.consolidate"


async def _tenant(org: str, namespace: str, name: str) -> None:
    """Store `name` again as a tracker registration of one workspace, as a turn that
    learned its tenant leaves it."""
    src = await source_store.latest_source(org, namespace, name)
    assert src is not None
    changed = dataclasses.replace(src, kind="linear", tenant_key="linear:org-acme")
    await source_store.insert_source(changed)


async def _current_clocks(org: str, copy: _mirrored_copy.MirroredCopy, name: str) -> None:
    """A clocks row whose permission clock is within its bound, as the source's last turn
    leaves it: a survivor whose clock is not known is refused."""
    at = datetime.now(UTC)
    row = catalog_store.stat_row(
        org,
        copy.mirror,
        copy.source,
        home_namespace=HUB,
        source_name=name,
        kind="clocks",
        computed_at=at,
        body=standing_body(at, clocks=True),
    )
    await catalog_store.write_stats([row])


def _session(mint_test_token: Any, org: str, subject: str, *, admin: bool = False) -> str:
    """A person's session: an org admin's, or one that reads `eng`, `r1` and `hub`."""
    return str(
        mint_test_token(
            org=org,
            namespaces=["*"] if admin else [ENG, R1, HUB],
            roles=["org_admin"] if admin else ["viewer"],
            subject=subject,
            is_service_account=False,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            first_party=True,
        )
    )


async def test_a_consolidation_repoints_the_label_of_the_rows_a_retiring_copy_stored(
    per_item: PerItemWorld,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """Fails when the dry run counts the rows carrying a shared item as left unserved, when
    the confirm leaves them carrying the retiring copy, or when the rows then read for a
    reader of the retiring copy who does not read the survivor's namespace."""
    w = per_item
    central = await _mirrored_copy.install(
        w.org,
        HUB,
        "# Pricing\n\nThe price list.\n",
        AccessList(emails=(email("x"), email("l"))),
        name="central",
        public_uri=w.p.public_uri,
    )
    await _tenant(w.org, ENG, "mirrored")
    await _tenant(w.org, HUB, "central")
    await _current_clocks(w.org, central, "central")
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    viewer = {"org": w.org, "namespace": HUB, "role": "viewer", "version": 1, "revoked_at": None}
    await grant_rows(w.store, [{**viewer, **granted, "subject": "x"}])
    w.tokens["x"] = _session(mint_test_token, w.org, "x")
    w.tokens["oa"] = _session(mint_test_token, w.org, "oa", admin=True)
    assert await _got(w, "x") == set(ROWS)
    assert await _got(w, "l") == set(ROWS)

    body = {
        "survivor": {"namespace": HUB, "name": "central"},
        "retiring": [{"namespace": ENG, "name": "mirrored"}],
    }
    dry = await w.ok("oa", OP, body)
    [retiring] = dry["retiring"]
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (2, 1, 1)
    assert (retiring["labelled_rows"], retiring["outcome"]) == (None, "retire")
    assert {"l", "r"} <= set(dry["losing_reach"]), dry["losing_reach"]

    sent = {**body, "dry_run": False, "preview_sha256": dry["preview_sha256"]}
    confirmed = await w.ok("oa", OP, sent)
    assert [r["done"] for r in confirmed["retiring"]] == [True]
    assert await _carried(w) == {ItemRef(central.mirror, central.uri)}
    assert await _got(w, "x") == set(ROWS)
    assert await _got(w, "l") == set()
