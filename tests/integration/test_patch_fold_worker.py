"""The `patch_fold` worker (`server/erasure/workers/patch_fold.py`) against a real
ClickHouse, on a database pair of the test's own (`_backup_database.own_database`): a pass
folds a partition whose patch part is due, a later pass reads it folded and the gauges
fall to 0, and a patch part written right after that fold is folded again, since a fold
covers only the patch parts written more than the clock margin before it.

Skips without LOOM_CH_HOST and where the restamp of `loom.documents` is a mutation
(lightweight updates off, or a replica on ClickHouse 26.12 or later): it then writes no
patch part."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core import patch_parts, replicas
from server.core.datetimes import naive_utc_now
from server.erasure.domain.retention_restamp import Entry, Statement
from server.erasure.store.retention_restamp import lightweight_update, restamp_sql
from server.erasure.workers import patch_fold
from server.storage import retention_state
from tests.integration._backup_database import OwnDatabase, own_database  # noqa: F401 — a fixture
from tests.integration._eventually import eventually

pytestmark = [pytest.mark.oldest_clickhouse]

TABLE = "loom.documents"
ORG = "acme"
KEY = (("table", TABLE),)


async def _restamp(ch: Any, days: int) -> None:
    statement = Statement((Entry(ORG, "eng", naive_utc_now(), days),))
    set_clause, where, params = restamp_sql(statement, retention=True, warm=False)
    await lightweight_update(TABLE, set_clause, where, params, orgs={ORG}, ch=ch)


async def _unfolded_tables(ch: Any) -> set[str]:
    on = await replicas.cluster(ch)
    return {u.table for u in await patch_parts.unfolded(cluster=on, ch=ch)}


async def _folded(ch: Any) -> bool:
    """A pass reads every partition of the table folded: its gauge reads 0."""
    await patch_fold.fold_pass(ch)
    return retention_state.readings("patch_rows_unfolded").get(KEY) == 0.0


@pytest.mark.asyncio
async def test_the_worker_folds_a_due_partition_and_again_after_a_later_patch(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = own_database.ch
    if retention_state.rewrite_path(TABLE, await retention_state.restamp_patches(ch)):
        pytest.skip("a restamp of loom.documents is a mutation here: it writes no patch part")
    # Every unfolded partition is due at once.
    monkeypatch.setattr(patch_fold, "FOLD_AGE", timedelta(0))
    monkeypatch.setattr(patch_fold, "_seen", set())
    await ch.execute(
        f"INSERT INTO {TABLE} (org, namespace, source_uri, content, version, retention_days)"
        " SELECT {org:String}, 'eng', concat('doc://', toString(number)), 'a document', 1, 30"
        " FROM numbers(5)",
        params={"org": ORG},
        settings={"async_insert": 0},
    )
    await _restamp(ch, 90)
    out = await patch_fold.fold_pass(ch)
    assert out["due"] >= 1 and out["folds_failed"] == 0
    assert retention_state.readings("patch_rows_unfolded")[KEY] == 5.0
    await eventually(lambda: _folded(ch), max_wait=120, interval=1, description="the fold")
    assert TABLE not in await _unfolded_tables(ch)
    assert retention_state.readings("patch_oldest_unfolded_age_seconds")[KEY] == 0.0

    # A patch part written after the fold was created, in its second or the next, is one
    # the fold may have left: the worker folds it again rather than read the done fold as
    # covering it.
    await _restamp(ch, 120)
    assert TABLE in await _unfolded_tables(ch)
    await eventually(lambda: _folded(ch), max_wait=120, interval=1, description="the second fold")
    rows = await ch.query_all(
        f"SELECT DISTINCT retention_days AS d FROM {TABLE} WHERE org = {{org:String}}",
        params={"org": ORG},
        settings={"apply_patch_parts": 0},
    )
    assert [int(r["d"]) for r in rows] == [120]
