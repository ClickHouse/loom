"""The people read's statement: the decision keys whose memory rows not deleted carry any of
a set of people tags (`decision:owner:<key>`, `decision:maker:<key>`), served by the
`tags_skip` bloom index of `loom.memory` (docs/architecture/decision-lineage.md, Versions
and their sources).

A row a person's tag stays on until it is deleted counts, whether or not it is served now
(an expired row, one whose stated end passed, a superseded one): a read that serves
decisions applies its own liveness to the keys. A row the caller's labels do not admit
counts for no one but a caller they admit (`label_scope`), rendered on `loom.memory`, so
the caller's own rows of a set read on its own rows count; as a listing of the
namespaces' decisions it counts no version an open publication request lets in."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, NamedTuple

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client

# One row a key: a key's rows of several writers are grouped. FINAL keeps each row's
# newest version, so a tag a later write removed, or a deleted row, matches nothing, and the
# label condition reads that version.
_NAMING: Final = """
SELECT namespace, memory_key,
  groupUniqArrayArray(arrayFilter(t -> has({tags:Array(String)}, t), tags)) AS matched
FROM loom.memory FINAL
WHERE org = {org:String}
  AND /*label*/
  AND memory_type = 'decision'
  AND tombstoned_at IS NULL
  AND hasAny(tags, {tags:Array(String)})
  AND (namespace, memory_key) > ({after_ns:String}, {after_key:String})
GROUP BY namespace, memory_key
ORDER BY namespace, memory_key
LIMIT {lim:UInt32}"""


class Tagged(NamedTuple):
    namespace: str
    memory_key: str
    tags: tuple[str, ...]  # the people tags of `tags` the key's rows carry


async def tagged(
    org: str,
    namespaces: Sequence[str],
    tags: Sequence[str],
    *,
    limit: int,
    after: tuple[str, str],
    ch: _CHClient | None = None,
) -> list[Tagged]:
    """The decision keys of `namespaces` whose rows not deleted carry any of `tags`, at
    most `limit`, ordered by (namespace, key) after `after`."""
    if not namespaces or not tags or limit <= 0:
        return []
    params: dict[str, object] = {
        "org": org,
        "tags": sorted(set(tags)),
        "after_ns": after[0],
        "after_key": after[1],
        "lim": limit,
    }
    label = label_scope.without_requested(await label_scope.scope(org, namespaces))
    sql = label_scope.fill(_NAMING, label, params, table="loom.memory")
    rows = await (ch or _default_client()).query_all(sql, params)
    return [
        Tagged(str(r["namespace"]), str(r["memory_key"]), tuple(sorted(r["matched"]))) for r in rows
    ]
