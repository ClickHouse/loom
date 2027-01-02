"""A consolidation of two per-item registrations of one upstream, asked by an org admin in
this process over HTTP (`per_item_world`), answers no count and retires the duplicate
without one.

Bot w's two rows of `eng~derived` carry `P`, a copy in `eng`'s mirror whose list names x
and l. The survivor `central` in `hub`, which x reads and l does not, holds a copy of the
same item under the same list. Both registrations hold their own credential of one tracker
workspace. Each item's list decides who reads a copy read per item, and neither list names
the admin, so no label state vouches that it reads every copy the consolidation counts:
its dry run answers each count null with `counts_withheld`, and a confirm with
`keep_reason`, whose outcome the counts decide, is refused `read_per_item` before any
count is read and leaves the rows as they were. With no option the duplicate retires
whatever it holds, so the dry run answers the hash, and the confirm retires `eng`'s
registration and stores the rows' label again with the survivor's copy in place of `P`:
the rows read for x, who reads `hub` and is on its list, and no more for l, who does not
read `hub`. The cases read the stored rows from ClickHouse, so they skip under the Postgres
authority, as `served` does.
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


async def test_an_admin_retires_a_duplicate_read_per_item_without_counts_and_repoints_its_label(
    per_item: PerItemWorld,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """Fails when the org admin, whom neither copy's list names, is answered a count over
    the copies read per item, when its confirm with `keep_reason` runs or is refused by
    anything but the registrations being read per item, or when its confirm with no option
    leaves the rows carrying the retiring copy or reading for a reader of it who does not
    read the survivor's namespace."""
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
    assert dry["counts_withheld"] is True and len(dry["preview_sha256"]) == 64
    assert dry["read_per_item"] is True
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (None, None, None)
    assert (retiring["labelled_rows"], retiring["outcome"]) == (None, "retire")
    assert {"l", "r"} <= set(dry["losing_reach"]), dry["losing_reach"]

    kept = {**body, "dry_run": False, "preview_sha256": "a" * 64, "keep_reason": "support"}
    headers = {"Authorization": f"Bearer {w.tokens['oa']}"}
    refused = await w.http.post(f"/v1/{OP}", json={"org": w.org, **kept}, headers=headers)
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "read_per_item")
    assert await _carried(w) == {w.item_p}
    assert await _got(w, "l") == set(ROWS)

    sent = {**body, "dry_run": False, "preview_sha256": dry["preview_sha256"]}
    confirmed = await w.ok("oa", OP, sent)
    assert [r["done"] for r in confirmed["retiring"]] == [True]
    assert confirmed["retiring"][0]["items"] is None
    assert await _carried(w) == {ItemRef(central.mirror, central.uri)}
    assert await _got(w, "x") == set(ROWS)
    assert await _got(w, "l") == set()
