"""The access-list groups a search's facet counts read (`document_facets.mirror_groups`),
run on clickhouse-local over the production `documents` and `chunks` tables: every group
of the live copies, in the mirrors named, of the sources named, whose chunks the count
set's terms keep, the largest first, each under the hash the admission term
(`document_facets.admission_sql`) compares. A defect these fail on: groups of one size
read in another order than that of their hashes, a group for a deleted copy, for a copy
of a source not named or for a copy whose chunks the terms leave out, and a hash the
admission term does not match."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.sources import mirror_uri, source_id_tag
from server.knowledge.store import document_facets
from server.knowledge.store.document_facets import MirrorGroup
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "org-a"
# A mirror, under a name the table's constraint stores an access list in, and the two
# mirrored sources whose copies it holds: `plans`, which the read names, and another.
MIRROR = "acl-" + "1" * 24
PLANS = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
U1 = AccessList(emails=("u1@example.com",))
U2 = AccessList(emails=("u2@example.com",))
BOTH = AccessList(emails=("u1@example.com", "u2@example.com"))
EVERYONE = AccessList(anyone=True)


def _uri(name: str, source: str = PLANS) -> str:
    return mirror_uri(f"doc://made-up/{name}", source)


def _copy(
    name: str,
    access: AccessList,
    *,
    source: str = PLANS,
    version: int = 1,
    deleted: bool = False,
    hidden: int = 0,
) -> list[str]:
    """The copy of `source`'s document `name` in the mirror, under `access`, and its one
    passage; a deleted copy is the later row of its document, with no passage of its
    own."""
    gone = "toDateTime('2026-05-02 00:00:00')" if deleted else "NULL"
    row = (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, access_json, "
        f"version, superseded_at, ingested_at) VALUES ('{ORG}', '{MIRROR}', "
        f"'{_uri(name, source)}', 'text', ['{source_id_tag(source)}'], '{to_json(access)}', "
        f"{version}, {gone}, toDateTime('2026-05-01 00:00:00'))"
    )
    if deleted:
        return [row]
    passage = (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags, "
        f"embedding_model, embedding_dim, embedding, hidden) VALUES ('{ORG}', '{MIRROR}', "
        f"'{_uri(name, source)}', 0, 'text', [], 'm', 3072, "
        f"arrayWithConstant(3072, toBFloat16(0.1)), {hidden})"
    )
    return [row, passage]


SETUP = [
    EMBEDDINGS[0],
    ddl("documents"),
    ddl("chunks"),
    # Three lists of `plans`, over three, two and two live copies.
    *_copy("one", U1),
    *_copy("two", U1),
    *_copy("three", U1),
    *_copy("four", U2),
    *_copy("five", U2),
    *_copy("six", BOTH),
    *_copy("ten", BOTH),
    # A deleted copy, a copy of another source, and a copy whose passage the terms leave
    # out, each under a list of its own.
    *_copy("seven", EVERYONE),
    *_copy("seven", EVERYONE, version=2, deleted=True),
    *_copy("eight", EVERYONE, source=OTHER),
    *_copy("nine", EVERYONE, hidden=1),
]
WHERE = ["org = {org:String}", "namespace IN {nss:Array(String)}", "hidden = 0"]
BOUND = {"org": ORG, "nss": [MIRROR]}


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    path: Path = tmp_path_factory.mktemp("mirror-lists")
    return KeptCH(path, *SETUP)


async def _groups(ch: KeptCH) -> list[MirrorGroup]:
    read = document_facets.mirror_groups(
        WHERE,
        BOUND,
        mirrors=[MIRROR],
        source_tags=[source_id_tag(PLANS)],
        coarse=None,
        timeout_s=30.0,
        ch=ch,  # type: ignore[arg-type]
    )
    return [group async for group in read]


async def test_every_group_of_the_live_copies_is_read_the_largest_first(stored: KeptCH) -> None:
    groups = await _groups(stored)
    assert [(g.namespace, g.source_id, g.representative, g.items, g.lists) for g in groups] == [
        (MIRROR, PLANS, _uri("one"), 3, 1),
        (MIRROR, PLANS, _uri("six"), 2, 1),
        (MIRROR, PLANS, _uri("five"), 2, 1),
    ]
    assert [g.access_json for g in groups] == [to_json(U1), to_json(BOTH), to_json(U2)]
    # The two groups of one size stand in the order of their hashes.
    assert groups[1].list_hash < groups[2].list_hash


async def test_each_group_carries_the_hash_the_admission_term_compares(stored: KeptCH) -> None:
    groups = await _groups(stored)

    async def counted(admitted: list[MirrorGroup]) -> list[str]:
        rows = await stored.query_all(
            "SELECT source_uri FROM loom.chunks "
            f"WHERE {' AND '.join([*WHERE, document_facets.admission_sql()])} ORDER BY source_uri",
            {
                **BOUND,
                "mirrors": [MIRROR],
                "admitted": [(g.namespace, g.source_id, g.list_hash) for g in admitted],
            },
        )
        return [str(r["source_uri"]) for r in rows]

    assert await counted(groups[:1]) == sorted(_uri(n) for n in ("one", "two", "three"))
    assert await counted(groups) == sorted(
        _uri(n) for n in ("one", "two", "three", "four", "five", "six", "ten")
    )
