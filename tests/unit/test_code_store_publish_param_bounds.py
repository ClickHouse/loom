"""A batch's publication binds no list past one form field to any one statement
(`store_publish._publish_batch`, `_slices`).

The statements that copy rows (`INSERT … SELECT`) run through the driver's command path,
which sends every bound parameter in the URL, and ClickHouse refuses a URL over
`http_max_uri_size` (1 MiB) with "HTTP request URI invalid or too long". The batch's paths
and the ids to remap are bound parameters, so a batch of 200 paths holding thousands of
chunks, or of long paths, passed it: the publication of such a member failed on every pass.
The store layer is a fake here, the statements it would send are recorded; the same sizes
against ClickHouse are `tests/integration/test_code_store_publish_uri_live_ch.py`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.app.index import erasing, seed_state, store_publish
from server.code.domain.index import stores
from server.code.domain.index.chunk_id import chunk_id_for
from server.core import leases
from server.core.ch_params import FIELD_BYTES

pytestmark = pytest.mark.asyncio

ORG, NS, STORE = "acme", "code-widgets", "crs-" + "a" * 24
OWN_SEED, STORE_SEED = "own-seed", "store-seed"
SERVED = "loom.code_chunks"


def _bytes(value: list[str]) -> int:
    return len(format_bind_value(value).encode())


class _Repo:
    """The statements `_publish_batch` sends, as (statement, paths, remap)."""

    def __init__(self, chunks_a_path: int, path_len: int = 20) -> None:
        self.paths = [f"src/{i:04d}/" + "d" * path_len + ".py" for i in range(200)]
        self.chunks_a_path = chunks_a_path
        self.sent: list[tuple[str, list[str], Any]] = []
        self.identity_reads: list[list[str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""

    async def own_chunk_identities(
        self, org: str, ns: str, paths: list[str], served: str
    ) -> list[dict[str, Any]]:
        self.identity_reads.append(list(paths))
        return [
            {
                "path": p,
                "scope": "",
                "content_hash": f"{n:064x}",
                "chunk_id": chunk_id_for(OWN_SEED, p, "", f"{n:064x}", 0),
            }
            for p in paths
            for n in range(self.chunks_a_path)
        ]

    async def pin_store_paths(self, org: str, store: str, paths: list[str]) -> None:
        return None

    async def store_mark(self, org: str, store: str) -> Any:
        return SimpleNamespace(open=False, mark_version=0)

    async def publish_store_rows(
        self, org: str, ns: str, store: str, paths: list[str], table: str, **kw: Any
    ) -> int:
        self.sent.append(("store_rows", paths, kw["remap"]))
        return 0

    async def publish_member_rows(self, org, ns, store, paths, served, **kw) -> int:  # type: ignore[no-untyped-def]
        self.sent.append(("member_rows", paths, kw["remap"]))
        return 0

    async def publish_member_tombstones(self, org, ns, store, paths, served, **kw) -> int:  # type: ignore[no-untyped-def]
        self.sent.append(("tombstones", paths, kw["remap"]))
        return 0

    async def publish_gaps(self, org, ns, store, paths, served, **kw) -> dict[str, int]:  # type: ignore[no-untyped-def]
        self.sent.append(("gaps", paths, kw["remap"]))
        return {"store_lacks": 0, "unnamed": 0, "stale": 0}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def lease(*a: Any, **kw: Any) -> AsyncIterator[None]:
        yield

    async def not_erased(org: str, ns: str) -> bool:
        return False

    async def seed_body(org: str, ns: str) -> dict[str, Any]:
        return {"chunk_id_seed": OWN_SEED}

    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(erasing, "being_erased", not_erased)
    monkeypatch.setattr(seed_state, "body", seed_body)
    monkeypatch.setattr(stores, "store", lambda org, store: SimpleNamespace(id_seed=STORE_SEED))


async def _run(repo: _Repo) -> list[tuple[str, list[str], Any]]:
    await store_publish._publish_batch(
        repo, ORG, NS, STORE, repo.paths, SERVED, [SERVED], store_publish.Published()
    )
    return repo.sent


async def test_the_ids_to_remap_are_bound_a_form_field_at_most_a_statement() -> None:
    repo = _Repo(chunks_a_path=40)  # 8,000 ids a side: about 320 KiB each
    sent = await _run(repo)
    for statement, paths, remap in sent:
        assert remap is not None
        assert _bytes(remap[0]) <= FIELD_BYTES, f"{statement}: the old ids bind past a field"
        assert _bytes(remap[1]) <= FIELD_BYTES, f"{statement}: the new ids bind past a field"
        assert _bytes(paths) <= FIELD_BYTES


async def test_a_long_path_batch_is_bound_a_form_field_at_most_a_statement() -> None:
    repo = _Repo(chunks_a_path=0, path_len=700)  # 200 paths of 700 bytes: 140 KiB
    sent = await _run(repo)
    assert sent
    assert all(_bytes(paths) <= FIELD_BYTES for _, paths, _ in sent)


async def test_every_path_and_id_is_published_once_per_statement_kind() -> None:
    repo = _Repo(chunks_a_path=40)
    sent = await _run(repo)
    for kind in ("store_rows", "member_rows", "tombstones", "gaps"):
        runs = [(paths, remap) for statement, paths, remap in sent if statement == kind]
        assert len(runs) > 1, "the batch is cut"
        assert sorted(p for paths, _ in runs for p in paths) == sorted(repo.paths)
        for paths, remap in runs:
            old, new = remap
            # each run's ids are those of its own paths, mapped to the store's
            want = {
                chunk_id_for(OWN_SEED, p, "", f"{n:064x}", 0): chunk_id_for(
                    STORE_SEED, p, "", f"{n:064x}", 0
                )
                for p in paths
                for n in range(40)
            }
            assert dict(zip(old, new, strict=True)) == want


async def test_a_batch_that_fits_is_one_statement_a_kind() -> None:
    repo = _Repo(chunks_a_path=2)
    sent = await _run(repo)
    assert [s for s, _, _ in sent] == ["store_rows", "member_rows", "tombstones", "gaps"]
    assert sent[0][1] == repo.paths


async def test_the_member_s_chunk_identities_are_read_a_form_field_at_most_a_statement() -> None:
    """The read that numbers a member's ids back to their parts binds the batch's paths:
    200 long paths are more than one field carries, so they are read in runs."""
    repo = _Repo(chunks_a_path=1, path_len=700)  # 200 paths of 700 bytes: 140 KiB
    await _run(repo)
    assert len(repo.identity_reads) > 1, "the batch is read in runs"
    assert all(_bytes(paths) <= FIELD_BYTES for paths in repo.identity_reads)
    assert sorted(p for paths in repo.identity_reads for p in paths) == sorted(repo.paths)
