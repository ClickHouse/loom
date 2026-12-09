"""A file's compiler-tier rows are as current as the last run of the tier that owns its
suffix (`compiler_tiers.SUFFIXES`): a TypeScript, Go or Python stub file is never read
fresh or stale against the C++ tier's run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.code.store.index import base as store_base
from server.core.ch import get_client
from tests.integration._resources import unique_org

TS, GO, STUB, CPP = "web/app.ts", "cmd/main.go", "lib/api.pyi", "src/core.cpp"
PATHS = [TS, GO, STUB, CPP]


def _ago(minutes: int) -> datetime:
    """Naive UTC, as the store's clock (`_now`) hands it out."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=minutes)


def _fast_tier_writes(ch_client: Any, org: str, ns: str, at: datetime) -> None:
    """The fast tier's row of every file, written when its bytes changed at `at`. The
    raw client reads a naive datetime as the host's local time, so it gets `at` marked
    UTC."""
    ch_client.insert(
        "loom.code_files",
        [[org, ns, p, at.replace(tzinfo=UTC)] for p in PATHS],
        column_names=["org", "namespace", "path", "created_at"],
    )


async def _tiers_ran(
    repo: CodeRepo,
    org: str,
    ns: str,
    at: datetime,
    keys: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each tier of `keys` moves its watermark at `at`."""
    with monkeypatch.context() as clock:
        clock.setattr(store_base, "_now", lambda: at)
        for key in keys:
            await repo.set_state(org, ns, key, "a" * 40)


@pytest.mark.asyncio
async def test_each_file_reads_against_the_watermark_of_the_tier_that_owns_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-tier-watermark"), "code-tier-watermark"
    await get_client().connect()
    repo = CodeRepo()

    _fast_tier_writes(ch_client, org, ns, _ago(180))
    await _tiers_ran(
        repo,
        org,
        ns,
        _ago(120),
        ["scip_commit_ts", "scip_commit_go", "scip_commit_py"],
        monkeypatch,
    )
    # no C++ run in the namespace: only the C++ file has no watermark to be current against
    assert await repo.scip_stale_paths(org, ns, PATHS) == {CPP}

    _fast_tier_writes(ch_client, org, ns, _ago(60))
    await _tiers_ran(repo, org, ns, _ago(30), ["scip_commit"], monkeypatch)
    # the C++ run after the rewrite says nothing about the other tiers' files
    assert await repo.scip_stale_paths(org, ns, PATHS) == {TS, GO, STUB}

    await _tiers_ran(repo, org, ns, _ago(15), ["scip_commit_ts"], monkeypatch)
    assert await repo.scip_stale_paths(org, ns, PATHS) == {GO, STUB}
