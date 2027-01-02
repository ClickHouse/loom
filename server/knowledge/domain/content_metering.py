"""The measures of a content namespace's `metering` rows and the arithmetic over them
(docs/architecture/content-shards.md#metering): their names, a batch's change to its
namespace's live documents and the bytes it writes, a statement's CPU split over the
namespaces it read, and the writer's quota check. Pure: the statements are
`server.knowledge.store.content_metering`'s.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.knowledge.domain.content_batch import STATE_OF, Entry, Op, Refusal, StoredHead

# A namespace's live documents, a running count of the signed deltas its writer's batches
# insert, which the daily recount corrects from its live heads.
DOCUMENTS: Final = "documents"
# The text bytes the namespace's writer batches wrote in the hour, which the rate quota
# reads.
WRITTEN_BYTES: Final = "written_bytes"
# The ClickHouse CPU, in microseconds, of the hour's statements on the shard's search
# service that read the namespace (`split`).
SEARCH_CPU: Final = "search_cpu_us"
# The namespace's bytes on disk, summed over the shard's tables, at the hour the worker read
# them: a level.
STORED_BYTES: Final = "stored_bytes"
# The namespace's chunks on the shard, its `segments` rows, at the hour the worker read its
# stored bytes: a level, which the operator's status sums by org
# (docs/architecture/content-directory.md#dedicated-shards).
CHUNKS: Final = "chunks"
# The worker's own row of each hour it metered a measure: `org_id` and `ns_id` 0, which
# no directory id takes, under `metered:<measure>`, inserted with the hour's rows.
MARKER_PREFIX: Final = "metered:"


def marker(measure: str) -> str:
    """The metric of the worker's row of an hour it metered `measure`."""
    return f"{MARKER_PREFIX}{measure}"


def named_namespaces(text: str) -> list[int]:
    """The namespace ids of a content statement's tag (`ch.namespaces_tag`) as the query log
    holds them, `1,2`; none for an empty or garbled list."""
    try:
        return sorted({int(n) for n in text.split(",") if n})
    except ValueError:
        return []


def live_delta(stored: Iterable[StoredHead], written: Iterable[Mapping[str, Any]]) -> int:
    """How many more live versions a batch's `written` head rows leave than `stored`, the
    newest rows step 1 read of its documents: +1 a new document or a restore, -1 a deletion,
    a take-back or an erasure of a live version, 0 a new version, whose head supersedes the
    live one, or a metadata change. A document has one live version at most."""
    before = {(h.doc_key, h.content_version): h.state == "live" for h in stored}
    after = dict(before)
    for row in written:
        after[(bytes(row["doc_key"]), int(row["content_version"]))] = row["state"] == "live"
    return sum(after.values()) - sum(before.values())


def entry_documents(e: Entry, own: Sequence[StoredHead]) -> int:
    """What `e` adds to its namespace's live documents (`live_delta`), from its document's
    heads `own` as step 1 read them, less those its op deletes after it (`retiring`): what
    the documents quota checks before the batch builds its rows. A metadata change and a
    scrub keep their version's state."""
    if not STATE_OF[e.op]:
        return 0
    if STATE_OF[e.op] == "live":
        added = 0 if any(h.state == "live" for h in own) else 1
        return max(added - e.retiring, 0)
    return -int(any(h.state == "live" and h.content_version == e.content_version for h in own))


def entry_bytes(e: Entry) -> int:
    """The text bytes `e` stores: a write's segments'; a restore indexes stored text again.
    What the byte and rate quotas check and `WRITTEN_BYTES` counts."""
    return sum(len(s.text.encode()) for s in e.segments) if e.op is Op.WRITE else 0


def split(total: int, weights: Mapping[int, int]) -> dict[int, int]:
    """`total` over the keys of `weights` in proportion to their weights, the remainder to
    the largest fractions, so the parts sum to `total`; evenly when no weight is above 0;
    {} for no keys."""
    keys = sorted(weights)
    if not keys:
        return {}
    shares = {k: max(weights[k], 0) for k in keys}
    whole = sum(shares.values())
    if whole == 0:
        shares, whole = dict.fromkeys(keys, 1), len(keys)
    parts = {k: total * shares[k] // whole for k in keys}
    left = total - sum(parts.values())
    by_fraction = sorted(keys, key=lambda k: (-(total * shares[k] % whole), k))
    for k in by_fraction[:left]:
        parts[k] += 1
    return parts


@dataclass(frozen=True)
class Usage:
    """An org's usage as the writer's quota check reads it: its live documents, its stored
    bytes at the last metered hour, and the bytes its writers wrote in the current hour."""

    documents: int = 0
    stored_bytes: int = 0
    written_bytes: int = 0


@dataclass(frozen=True)
class Limits:
    """An org's limits on what its content namespaces hold and write in an hour; 0 is
    none."""

    documents: int = 0
    stored_bytes: int = 0
    written_bytes_per_hour: int = 0


def past_quota(
    usage: Usage, limits: Limits, adds: Sequence[tuple[int, int] | None]
) -> dict[int, Refusal]:
    """The entries of a batch to refuse QUOTA_EXCEEDED, each by the unit it would pass, from
    what each adds (`adds`: its live documents and its bytes, None for an entry already
    refused). The entries that give documents back come first, then the rest in order, each
    against `usage` plus what the entries before it admitted: one that adds documents past
    the documents limit, or bytes past the stored or written bytes limit, is refused, and
    one that adds neither is admitted whatever the org holds. So a batch that deletes one
    document and adds another at the limit fits in whichever order it names them."""
    documents, stored, written = usage.documents, usage.stored_bytes, usage.written_bytes
    refused: dict[int, Refusal] = {}
    order = sorted(range(len(adds)), key=lambda i: (adds[i] or (0, 0))[0] >= 0)
    for i in order:
        added = adds[i]
        if added is None:
            continue
        docs, size = added
        if docs > 0 and limits.documents and documents + docs > limits.documents:
            refused[i] = Refusal.QUOTA_DOCUMENTS
        elif size > 0 and limits.stored_bytes and stored + size > limits.stored_bytes:
            refused[i] = Refusal.QUOTA_STORED_BYTES
        elif (
            size > 0
            and limits.written_bytes_per_hour
            and written + size > limits.written_bytes_per_hour
        ):
            refused[i] = Refusal.QUOTA_WRITTEN_BYTES
        else:
            documents, stored, written = documents + docs, stored + size, written + size
    return refused
