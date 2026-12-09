"""ClickHouse workload scheduling for search: a search's reads name the workload
`memory_search_workloads` maps its org to (ClickHouse's `workload` setting), so the
server shares CPU and query slots between org classes by the weights and limits an
admin gave those workloads. The workloads are server configuration (`CREATE RESOURCE`,
`CREATE WORKLOAD`), never created by Loom.

A workload is sent only when every replica can schedule into it: it has a CPU resource,
and the workload exists there as a leaf (no child) with a parent, since a leaf that is
its own root is bounded by nothing. Each process probes that every
`memory_search_workload_probe_interval_s`, beside the search that finds the last probe
expired, and a search never waits for it. Until a probe answers, after a failed one, and
for an org mapped to no workload, the search sends none and the org's vector-scan slots
(`server.core.tenant_slots`) are its only bound.

A query the server refuses for its workload (672: the workload gained a child; 673: it
is gone and the server throws on unknown workloads) stops this process sending that
workload until the next probe, and the read runs once more without it. A full queue
(745) or a slot wait past `memory_search_workload_admission_timeout_ms` (1019) answers
429. The slot wait is sent only to servers of 26.9 or later, which know the setting."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterable
from typing import Any

from server.core.background import detached_task
from server.core.ch_errors import error_code
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST, version_key
from server.settings import settings

log = logging.getLogger(__name__)

# The first release that knows `workload_admission_timeout_ms`.
ADMISSION_TIMEOUT_SINCE = (26, 9)

# The leaves every replica can schedule into, the lowest replica version, and when the
# probe that found them ran (monotonic; 0 = never).
_usable: frozenset[str] = frozenset()
_version: tuple[int, ...] = ()
_probed_at = 0.0
_probing: asyncio.Task[None] | None = None
# The mapped workloads the last probe found unusable, logged when they change.
_missing: tuple[str, ...] = ()


def reset() -> None:
    global _usable, _version, _probed_at, _probing, _missing
    if _probing is not None:
        _probing.cancel()
    _usable, _version, _probed_at, _probing, _missing = frozenset(), (), 0.0, None, ()


def _workloads() -> dict[str, str]:
    """`memory_search_workloads`, read on each use as the setting is live; an entry whose
    workload is not a non-empty string is left out, as a server refuses an empty one."""
    raw = str(settings.memory_search_workloads)
    parsed = json.loads(raw) if raw.strip() else {}
    return {str(k): v.strip() for k, v in parsed.items() if isinstance(v, str) and v.strip()}


def for_org(org: str) -> tuple[str, int]:
    """The workload `org`'s search reads name ('' = none) and the slot wait to send with it
    (0 = none), starting a probe when the last one expired."""
    workloads = _workloads()
    name = workloads.get(org) or workloads.get("*", "")
    if not name:
        return "", 0
    if time.monotonic() - _probed_at >= float(settings.memory_search_workload_probe_interval_s):
        _start_probe()
    if name not in _usable:
        return "", 0
    timeout = int(settings.memory_search_workload_admission_timeout_ms)
    return name, timeout if _version >= ADMISSION_TIMEOUT_SINCE else 0


def refused(name: str, e: BaseException) -> None:
    """The server refused a read for `name`: send it no more until the next probe."""
    global _usable
    if name in _usable:
        log.warning("ClickHouse refused the search workload %r; not sending it: %s", name, e)
        _usable = _usable - {name}


def _start_probe() -> None:
    global _probing
    if _probing is None or _probing.done():
        _probing = detached_task(probe(), name="loom-search-workload-probe")


def probe_sql(cluster: str) -> str:
    """One row per replica (`host`), per CPU resource (`cpu`) and per workload
    (`workload`, its parent in `parent`), on every replica of `cluster` ('' = this server
    alone); every replica must answer."""

    def source(table: str) -> str:
        return f"clusterAllReplicas('{cluster}', system.{table})" if cluster else f"system.{table}"

    return (
        f"SELECT hostName() AS host, 'host' AS kind, version() AS name, '' AS parent "
        f"FROM {source('one')} "
        f"UNION ALL SELECT hostName(), 'cpu', name, '' FROM {source('resources')} "
        "WHERE unit = 'CPUNanosecond' "
        f"UNION ALL SELECT hostName(), 'workload', name, parent FROM {source('workloads')} "
        "SETTINGS skip_unavailable_shards = 0"
    )


def usable_leaves(rows: Iterable[dict[str, Any]]) -> tuple[frozenset[str], tuple[int, ...]]:
    """The workloads every replica can schedule into, and the lowest replica's release."""
    hosts: dict[str, str] = {}
    cpu: set[str] = set()
    leaves: dict[str, set[str]] = {}
    parents: dict[str, set[str]] = {}
    for row in rows:
        host, kind, name = str(row["host"]), str(row["kind"]), str(row["name"])
        if kind == "host":
            hosts[host] = name
        elif kind == "cpu":
            cpu.add(host)
        else:
            parent = str(row["parent"])
            parents.setdefault(host, set()).add(parent)
            if parent:
                leaves.setdefault(host, set()).add(name)
    if not hosts:
        return frozenset(), ()
    usable: set[str] | None = None
    for host in hosts:
        here = leaves.get(host, set()) - parents.get(host, set()) if host in cpu else set()
        usable = here if usable is None else usable & here
    return frozenset(usable or ()), min(version_key(v) for v in hosts.values())


async def probe(ch: Any = None) -> None:
    """Find the workloads this process may send. A failed probe sends none until the
    next one: a workload is a bound to add, never one a search depends on."""
    global _usable, _version, _probed_at, _missing
    from server.core.ch import get_client, set_query_tag

    set_query_tag("ch.search_workload_probe")
    _probed_at = time.monotonic()
    client = ch or get_client()
    try:
        try:
            rows = await client.query_all(probe_sql(settings.ch_cluster))
        except Exception as e:
            if error_code(e) != CLUSTER_DOESNT_EXIST:
                raise
            rows = await client.query_all(probe_sql(""))  # one server, no cluster
        usable, version = usable_leaves(rows)
    except Exception as e:  # noqa: BLE001 — the probe must not fail a search
        log.warning("the search workload probe failed; sending no workload: %s", e)
        usable, version = frozenset(), ()
    missing = tuple(sorted(set(_workloads().values()) - usable))
    if missing and missing != _missing:
        log.warning("search workloads not usable on every replica: %s", ", ".join(missing))
    _usable, _version, _missing = usable, version, missing
