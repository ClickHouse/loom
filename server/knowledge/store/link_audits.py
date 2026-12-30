"""`loom.link_audit_labels`: audit samples of a source's reference extractors and their
labels, keyed by the extractor version a precision bound is computed over
(docs/architecture/links.md#tables-and-keys), the draw of new samples from
`loom.item_links`, and the retirement of a removed source's rows and of the versions a
profile stops running.

A row's key prefix is one extractor version of one source, under the source's
registration namespace and name; its label counts are one aggregate over that prefix.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import AUDIT_TABLE, LINK_TABLE

# Every column of loom.link_audit_labels, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "source_name",
    "extractor_id",
    "extractor_version",
    "sample_id",
    "owner_namespace",
    "owner_uri",
    "owner_revision",
    "relation",
    "from_address",
    "to_address",
    "span_start",
    "span_end",
    "label",
    "labelled_at",
    "removed",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "version",
)

# A link's sample id: its key in `item_links` hashed, 16 hex digits (`hex` drops leading
# zero bytes, so the text is padded back).
SAMPLE_ID_SQL: Final = (
    "leftPad(lower(hex(cityHash64(namespace, owner_uri, asserter, relation, to_key, "
    "from_key))), 16, '0')"
)
# A drawn sample's version, above a retired sample of the same link (`retired_row`).
# Every label's is above it, so a sample drawn again by a concurrent call never undoes a
# label.
SAMPLE_VERSION: Final = 1
# The columns a sample is shown and labelled from.
_SAMPLE_COLUMNS: Final = ", ".join(c for c in COLUMNS if c not in {"removed", "labelled_at"})
# One extractor version's rows, retired ones included: the key's prefix.
_KEY: Final = (
    "org = {org:String} AND namespace = {ns:String} AND source_name = {src:String} "
    "AND extractor_id = {ext:String} AND extractor_version = {v:UInt32}"
)
# One extractor version's samples.
_VERSION: Final = f"{_KEY} AND removed = 0"


def _version_params(
    org: str, namespace: str, source: str, extractor: str, version: int
) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "src": source, "ext": extractor, "v": version}


class Position(NamedTuple):
    """Where a draw's arm reads on from in one extractor version's links: past this key,
    `item_links`' sort key after the org, the namespace and the one asserter. A start's
    arm begins before every link of its owner."""

    owner_uri: str
    relation: str = ""
    to_key: int = 0
    from_key: int = 0


def _arm(i: int, undrawn: str) -> str:
    """The `i`th arm of a draw: the asserter's links stored live past one position, in key
    order, where `undrawn` holds (not drawn yet), each with the arm's number. Read without
    FINAL, which would read the arm's whole key range, so it stops at its limit."""
    return (
        f"(SELECT {i} AS arm, owner_uri, relation, from_address, to_address, to_key, "
        f"from_key, {SAMPLE_ID_SQL} AS sample_id FROM {LINK_TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND owner_uri >= {{o{i}:String}} AND (owner_uri, relation, to_key, from_key) > "
        f"({{o{i}:String}}, {{r{i}:String}}, {{t{i}:UInt64}}, {{f{i}:UInt64}}) "
        f"AND asserter = {{asserter:String}} AND removed = 0 AND {undrawn} "
        "ORDER BY org, namespace, owner_uri, asserter, relation, to_key, from_key "
        "LIMIT {per:UInt32})"
    )


async def candidates(
    org: str,
    owner_namespace: str,
    asserter: str,
    arms: Sequence[Position],
    drawn: Sequence[str],
    *,
    per: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `per` links of `asserter` past each of `arms`, past the sample ids in
    `drawn`, by arm in the order given, then in key order, each with its arm's index: one
    key-range arm per position, joined in one statement, each reading about two granules
    of each part that holds its range. Arms from near positions may answer a link twice,
    and a version answered may be one a later version retracted (`live_samples`). The
    drawn ids are bound once for every arm, in as many parameters as they fill
    (`ch_params.none_of`), however many samples the version holds."""
    if not arms:
        return []
    undrawn, bound = ch_params.none_of(SAMPLE_ID_SQL, drawn, "drawn")
    params: dict[str, Any] = {
        "org": org,
        "ns": owner_namespace,
        "asserter": asserter,
        "per": per,
        **bound,
    }
    for i, p in enumerate(arms):
        params |= {
            f"o{i}": p.owner_uri,
            f"r{i}": p.relation,
            f"t{i}": p.to_key,
            f"f{i}": p.from_key,
        }
    # The arms' rows come back in no set order: the outer sort puts them back in order.
    union = " UNION ALL ".join(_arm(i, undrawn) for i in range(len(arms)))
    rows = await (ch or _default_client()).query_all(
        "SELECT arm, owner_uri, relation, from_address, to_address, to_key, from_key, sample_id "
        f"FROM ({union}) ORDER BY arm, owner_uri, relation, to_key, from_key",
        params=params,
    )
    return [dict(r) for r in rows]


# The sample ids of an asserter's links of some owners whose newest version is live:
# keyed by owner and read without FINAL, the newest version of each key by `LIMIT 1 BY`,
# as the write path reads them.
_LIVE: Final = (
    f"SELECT sample_id FROM (SELECT removed, {SAMPLE_ID_SQL} AS sample_id FROM {LINK_TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND owner_uri IN {owners:Array(String)} AND asserter = {asserter:String} "
    "ORDER BY owner_uri, relation, to_key, from_key, version DESC "
    "LIMIT 1 BY owner_uri, relation, to_key, from_key) WHERE removed = 0"
)


async def live_samples(
    org: str,
    owner_namespace: str,
    asserter: str,
    owners: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> set[str]:
    """The sample ids of the links of `asserter` that `owners` hold live now: one keyed
    read per form field's worth of owners."""
    client = ch or _default_client()
    out: set[str] = set()
    with sequential_reads():
        for part in ch_params.chunks(sorted(set(owners))):
            rows = await client.query_all(
                _LIVE,
                params={"org": org, "ns": owner_namespace, "asserter": asserter, "owners": part},
            )
            out |= {str(r["sample_id"]) for r in rows}
    return out


def sample_row(
    *,
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    owner_namespace: str,
    owner_revision: int,
    link: Mapping[str, Any],
    span: tuple[int, int],
    actor: str,
    retired: int = 0,
) -> dict[str, Any]:
    """The unlabelled row of one drawn link, with the span of the match that asserts it
    in the owner's text at `owner_revision`, the revision that text was read at; above
    `retired`, the version of a retired sample of the same link."""
    return {
        "org": org,
        "namespace": namespace,
        "source_name": source,
        "extractor_id": extractor,
        "extractor_version": version,
        "sample_id": str(link["sample_id"]),
        "owner_namespace": owner_namespace,
        "owner_uri": str(link["owner_uri"]),
        "owner_revision": owner_revision,
        "relation": str(link["relation"]),
        "from_address": str(link["from_address"]),
        "to_address": str(link["to_address"]),
        "span_start": span[0],
        "span_end": span[1],
        "label": "unlabelled",
        "removed": 0,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "version": retired + SAMPLE_VERSION,
    }


def recut_row(row: Mapping[str, Any], owner_revision: int, span: tuple[int, int]) -> dict[str, Any]:
    """`row`, an unlabelled sample whose owner changed since it was drawn, cut again from
    the owner's text at `owner_revision`: a version above the stored one and far below
    every label's, so a label given meanwhile stands."""
    return {
        **{c: row[c] for c in COLUMNS if c in row},
        "owner_revision": owner_revision,
        "span_start": span[0],
        "span_end": span[1],
        "removed": 0,
        "version": int(row["version"]) + 1,
    }


def retired_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """`row`, an unlabelled sample whose owner or match is gone, retired: a version above
    the stored one and far below every label's, so a label given meanwhile stands. It
    leaves the samples a call answers again and the unlabelled count, and a later draw
    may take its link again (`sample_row`'s `retired`)."""
    return {
        **{c: row[c] for c in COLUMNS if c in row},
        "removed": 1,
        "version": int(row["version"]) + 1,
    }


async def insert_samples(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    if rows:
        await (ch or _default_client()).insert(AUDIT_TABLE, rows)


async def samples(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every sample of one extractor version, labelled or not, by sample id: those its
    admins labelled, those drawn and not labelled yet, which a call answers again before
    it draws more, and those retired (`removed` 1), whose links a draw may take again.
    Read on every replica's writes, as are `sample` and `counted_samples`, so a call sees
    the samples and labels an earlier one wrote."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_SAMPLE_COLUMNS}, removed FROM {AUDIT_TABLE} FINAL WHERE {_KEY} "
            "ORDER BY sample_id",
            params=_version_params(org, namespace, source, extractor, version),
        )
    return [dict(r) for r in rows]


async def sample(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    sample_id: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """One sample of one extractor version, by its key; None when it is not stored."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_SAMPLE_COLUMNS} FROM {AUDIT_TABLE} FINAL "
            f"WHERE {_VERSION} AND sample_id = {{id:String}} LIMIT 1",
            params={**_version_params(org, namespace, source, extractor, version), "id": sample_id},
        )
    return dict(rows[0]) if rows else None


def label_row(
    row: Mapping[str, Any], label: str, *, agent: str, user_id: str, session_id: str, actor: str
) -> dict[str, Any]:
    """`row`, a stored sample, labelled by the caller: a new version above the stored
    one."""
    return {
        **{c: row[c] for c in COLUMNS if c in row},
        "label": label,
        "labelled_at": utc_now(),
        "removed": 0,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "actor": actor,
        "version": max(time.time_ns(), int(row["version"]) + 1),
    }


async def insert_label(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(AUDIT_TABLE, [row])


# The labels among the rows a statement reads, for the org's counts.
_LABELLED: Final = (
    "countIf(label = 'correct') AS correct, countIf(label = 'incorrect') AS incorrect"
)


# A FINAL read of the version's samples in sample-id order stops near its LIMIT only on one
# thread and in blocks of one granule of the table (index_granularity 256): by default its
# merge emits blocks of max_block_size rows, about 65,000, and its threads read their
# ranges ahead, so each page would read every sample of the version past its start.
_COUNTED_IN_ORDER = " SETTINGS max_threads = 1, max_block_size = 256"


async def counted_samples(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    *,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of an extractor version's samples, labelled or not: the first `limit` in
    sample-id order past `after` ('' for the first), with the columns that decide whether
    a caller may read one and its label. A page of fewer than `limit` is the last. What an
    answer's counts and its verdict are taken over. A page reads the samples it takes and
    up to a few granules of each part around them (`_COUNTED_IN_ORDER`), so the pages of a
    version read its samples about once."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT sample_id, owner_namespace, owner_uri, from_address, to_address, label "
            f"FROM {AUDIT_TABLE} FINAL WHERE {_VERSION} AND sample_id > {{after:String}} "
            f"ORDER BY sample_id LIMIT {{limit:UInt32}}{_COUNTED_IN_ORDER}",
            params={
                **_version_params(org, namespace, source, extractor, version),
                "after": after,
                "limit": limit,
            },
        )
    return [dict(r) for r in rows]


async def org_label_counts(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The labels of every extractor version of the org that has any, by (namespace,
    source, extractor, version): read on every replica's writes, so the serving index a
    label drops is read again with that label."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT namespace, source_name, extractor_id, extractor_version, {_LABELLED} "
            f"FROM {AUDIT_TABLE} FINAL WHERE org = {{org:String}} AND removed = 0 "
            "GROUP BY namespace, source_name, extractor_id, extractor_version",
            params={"org": org},
        )
    return [dict(r) for r in rows]


async def audited_versions(
    org: str,
    namespace: str,
    source: str,
    extractors: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, int]]:
    """The (extractor, version) pairs among `extractors` that hold a live sample or label
    of the source, read on every replica's writes: the versions a profile change may not
    give to another rule."""
    if not extractors:
        return set()
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT extractor_id, extractor_version FROM {AUDIT_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {src:String} "
            "AND extractor_id IN {ids:Array(String)} AND removed = 0",
            params={"org": org, "ns": namespace, "src": source, "ids": sorted(set(extractors))},
        )
    return {(str(r["extractor_id"]), int(r["extractor_version"])) for r in rows}


def _retire(where: str) -> str:
    """An INSERT ... SELECT that retires each live row `where` names, one version above
    it, keeping who wrote it, so a user erasure still finds a label. The filter reads the
    stored `removed` in the inner query, since beside the outer list it would be the
    replacement's."""
    return (
        f"INSERT INTO {AUDIT_TABLE} ({', '.join(COLUMNS)}) SELECT "
        + ", ".join({"removed": "1", "version": "version + 1"}.get(c, c) for c in COLUMNS)
        + f" FROM (SELECT * FROM {AUDIT_TABLE} FINAL WHERE {where} AND removed = 0)"
    )


_NAMESPACE: Final = "org = {org:String} AND namespace = {ns:String}"
_RETIRE_SOURCES: Final = _retire(f"{_NAMESPACE} AND source_name IN {{names:Array(String)}}")
_RETIRE_VERSIONS: Final = _retire(
    f"{_NAMESPACE} AND source_name = {{src:String}} "
    "AND (extractor_id, extractor_version) IN {versions:Array(Tuple(String, UInt32))}"
)


async def retire_sources(
    org: str, namespace: str, names: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every sample and label of the sources `names` of `namespace`, which were removed or
    retired with their namespace, retired: a source added again under one of the names is
    audited from no label. One statement for each list of names a parameter carries, a
    decision statement: what it lists is what stops counting."""
    client = ch or _default_client()
    with sequential_reads(), decision_reads():
        for part in ch_params.chunks(sorted(set(names))):
            await client.execute(
                _RETIRE_SOURCES, {"org": org, "ns": namespace, "names": part}, dedup=False
            )


async def retire_versions(
    org: str,
    namespace: str,
    source: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Every sample and label of the source's extractor `versions`, (id, version) pairs a
    profile apply stops running, retired: a rule that later takes one of them, a shipped
    rule of a later release included, is audited from no label. One statement for each
    list of pairs a parameter carries, a decision statement as `retire_sources`' is;
    none for no pair."""
    client = ch or _default_client()
    with sequential_reads(), decision_reads():
        for part in ch_params.chunks(sorted(set(versions))):
            await client.execute(
                _RETIRE_VERSIONS,
                {"org": org, "ns": namespace, "src": source, "versions": part},
                dedup=False,
            )


async def labelled_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """The orgs that hold a label of any extractor version, sorted, read on every
    replica's writes."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT org FROM {AUDIT_TABLE} FINAL "
            "WHERE removed = 0 AND label != 'unlabelled' ORDER BY org"
        )
    return [str(r["org"]) for r in rows]
