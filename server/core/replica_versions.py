"""Reads that ask every replica a cluster lists which rows it holds (`unconfirmed.Listing`),
in one statement through `clusterAllReplicas`: the confirm of a write under the Postgres
authority (`server.memory.store.visibility`) and the settle of a failed knowledge write
under the ClickHouse authority (`server.knowledge.store.documents`).

Each read is a block whose inner SELECT every replica runs on its own parts, answering
for each key it holds the key's index in the caller's list (from 1) and a version. The
block aggregates them inside `view()`, so a replica that holds none of the keys still
answers, with an empty list; `skip_unavailable_shards = 0` fails the statement when a
listed replica does not answer. The same statement reads how many servers the cluster
lists now, each a host and port, and an answer from fewer distinct servers (host name and
TCP port) is no answer. Each replica reads with no sequential consistency and no query
cache.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.core.cell_ch import CLUSTER_SQL

# The statement's settings (under which an aggregate over no rows returns its row, so a
# replica holding none answers), and each replica's own read whatever a profile sets.
_SETTINGS = f"{CLUSTER_SQL}, select_sequential_consistency = 0"
# The servers the cluster lists now, read on the server the statement runs on.
_LISTED = (
    "SELECT '' AS t, '' AS h, toUInt16(0) AS p, [(toUInt64(count()), toUInt64(0))] AS seen "
    "FROM (SELECT DISTINCT host_name, port FROM system.clusters WHERE cluster = {cluster:String})"
)


def _block(n: int, inner: str) -> str:
    """Read `n`'s block (its name bound as `t{n}`): `inner`, a SELECT of `i` (a key's
    index) and `v` (its version), aggregated per replica."""
    return (
        f"SELECT {{t{n}:String}} AS t, h, p, seen FROM clusterAllReplicas({{cluster:String}}, "
        f"view(SELECT hostName() AS h, tcpPort() AS p, groupArray((i, v)) AS seen FROM ({inner})))"
    )


async def versions_on_replicas(
    ch: Any, cluster: str, reads: Sequence[tuple[str, str]], params: Mapping[str, Any]
) -> dict[str, list[dict[int, int]]] | None:
    """Each of `reads` (a name, and an inner SELECT of `i` and `v` over `params`) on every
    replica of `cluster`, in one statement: for each name, what each server answered, as
    {index: version}. None when fewer distinct servers answered a read than the cluster
    lists."""
    blocks = [_LISTED, *(_block(n, inner) for n, (_, inner) in enumerate(reads))]
    named = {f"t{n}": name for n, (name, _) in enumerate(reads)}
    rows = await ch.query_all(
        " UNION ALL ".join(blocks) + f" {_SETTINGS}", {**params, **named, "cluster": cluster}
    )
    listed = 1
    answers: dict[str, dict[tuple[str, int], dict[int, int]]] = {}
    for r in rows:
        if not r["t"]:  # `_LISTED`'s row: [(servers, 0)]
            listed = max(listed, int(r["seen"][0][0]))
            continue
        server = (str(r["h"]), int(r["p"]))
        answers.setdefault(str(r["t"]), {})[server] = {int(i): int(v) for i, v in r["seen"]}
    if any(len(answers.get(name, {})) < listed for name, _ in reads):
        return None
    return {name: list(answers[name].values()) for name, _ in reads}
