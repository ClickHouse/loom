"""ClickHouse workload scheduling for search: the reads of a memory search op
(`memory.search` and its time-field form, `memory.search_trace`, `memory.ask`, and every op
that runs them) name the workload `memory_search_workloads` maps the org it reads to
(ClickHouse's `workload` setting), so the server shares CPU and query slots between org
classes by the weights and limits an admin gave those workloads. The workloads are server
configuration (`CREATE RESOURCE`, `CREATE WORKLOAD`), never created by Loom.

A workload is sent only while every replica can schedule into it: it has a CPU resource, and
the workload exists there as a leaf (no child) with a parent, since a leaf that is its own
root is bounded by nothing. Each process probes that every
`memory_search_workload_probe_interval_s`, beside the search that finds the last probe
expired, and a search never waits for it. Until a probe answers, after a failed one, and for
an org mapped to no workload, a search sends none and the org's vector-scan slots
(`server.core.tenant_slots`) are its only bound. A search whose scans no request counts (a
worker's, the CLI's, `code.ask`'s memory enrichment, whose answer is cached for every
reader) sends none either.

Whether to send the workload, and its slot wait, is judged as each read is sent through
`query_one`, `query_all` or `query_columns` (`server.core.ch`), which handle its refusals. A
read the server refuses for its workload (672: the workload gained a child; 673: it is gone
and the server throws on unknown workloads) stops this process sending that workload until
the next probe that starts after it, and the read runs once more without it; a read refused
for the slot wait setting (115, a server older than 26.9) stops the slot wait the same way.
A full queue (745) or a slot wait past `memory_search_workload_admission_timeout_ms` (1019)
answers 429."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.core import tenant_slots
from server.core.background import detached_task
from server.core.ch_errors import error_code
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST, version_key
from server.settings import settings

log = logging.getLogger(__name__)

# The first release that knows `workload_admission_timeout_ms`.
ADMISSION_TIMEOUT_SINCE = (26, 9)

# The workload the reads in this context name ('' = none).
WORKLOAD: ContextVar[str] = ContextVar("ch_search_workload", default="")

# The leaves every replica can schedule into, whether every replica knows the slot wait, and
# when the last probe started (monotonic; None = never).
_usable: frozenset[str] = frozenset()
_slot_wait_known = False
_probed_at: float | None = None
_probing: asyncio.Task[None] | None = None
# What a server refused since the running probe started, which its answer must not undo.
_refused_since: set[str] = set()
_slot_wait_refused = False
# The mapped workloads the last probe found unusable, logged when they change.
_missing: tuple[str, ...] = ()


def reset() -> None:
    global _usable, _slot_wait_known, _probed_at, _probing, _slot_wait_refused, _missing
    if _probing is not None:
        _probing.cancel()
    _usable, _slot_wait_known, _probed_at, _probing = frozenset(), False, None, None
    _slot_wait_refused, _missing = False, ()
    _refused_since.clear()


@contextmanager
def search_workload(name: str) -> Iterator[None]:
    """Every read statement in this block names the workload `name` ('' = none)."""
    token = WORKLOAD.set(name)
    try:
        yield
    finally:
        WORKLOAD.reset(token)


def scheduled[**P, R](handler: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Run a memory search op, whose first argument is its input, in the workload of the org
    it reads; the tasks it starts copy the context, and so the workload. A search whose scans
    no request counts (a worker's, the CLI's, `code.ask`'s cached enrichment) runs in none,
    as it takes no vector-scan slot of its own."""

    @functools.wraps(handler)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        if not tenant_slots.counted():
            return await handler(*args, **kwargs)
        with search_workload(for_org(str(args[0].org))):  # type: ignore[attr-defined]
            return await handler(*args, **kwargs)

    return run


def _workloads() -> dict[str, str]:
    """`memory_search_workloads`, read on each use as the setting is live; an entry that is
    not a string, or is blank, names no workload."""
    raw = str(settings.memory_search_workloads)
    parsed = json.loads(raw) if raw.strip() else {}
    return {str(k): v.strip() if isinstance(v, str) else "" for k, v in parsed.items()}


def for_org(org: str) -> str:
    """The workload `org`'s search reads name: its own entry, else the `"*"` one; '' when
    neither names one. Starts a probe when the last one expired."""
    workloads = _workloads()
    name = workloads[org] if org in workloads else workloads.get("*", "")
    if not name:
        return ""
    interval = float(settings.memory_search_workload_probe_interval_s)
    if _probed_at is None or time.monotonic() - _probed_at >= interval:
        _start_probe()
    return name


def sendable(name: str) -> bool:
    """Whether a read may name `name` now: the last probe found it usable on every replica,
    and no server refused it since."""
    return name in _usable


def slot_wait_ms() -> int:
    """The slot wait to send with a workload: 0 while some replica may not know it."""
    if not _slot_wait_known:
        return 0
    return int(settings.memory_search_workload_admission_timeout_ms)


def refused(name: str, e: BaseException) -> None:
    """The server refused a read for `name`: send it no more until the next probe."""
    global _usable
    _refused_since.add(name)
    if name in _usable:
        log.warning("ClickHouse refused the search workload %r; not sending it: %s", name, e)
        _usable = _usable - {name}


def slot_wait_refused(e: BaseException) -> None:
    """A server did not know the slot wait setting: send it no more until the next probe."""
    global _slot_wait_known, _slot_wait_refused
    _slot_wait_refused = True
    if _slot_wait_known:
        log.warning("a ClickHouse replica does not know the search slot wait: %s", e)
        _slot_wait_known = False


def _start_probe() -> None:
    global _probing
    if _probing is None or _probing.done():
        _probing = detached_task(probe(), name="loom-search-workload-probe")


def probe_sql(cluster: str) -> str:
    """One row per replica (`host`), per CPU resource (`cpu`) and per workload (`workload`,
    its parent in `parent`), on every replica of `cluster` ('' = this server alone); every
    replica must answer."""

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


async def probe() -> None:
    """Find the workloads this process may send. A failed probe sends none until the next
    one: a workload is a bound to add, never one a search depends on."""
    global _usable, _slot_wait_known, _probed_at, _slot_wait_refused, _missing
    from server.core.ch import get_client, set_query_tag

    set_query_tag("ch.search_workload_probe")
    _probed_at = time.monotonic()
    _refused_since.clear()
    _slot_wait_refused = False
    try:
        client = get_client()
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
    # A refusal that came in while this probe ran describes a later state than its answer.
    usable = usable - _refused_since
    missing = tuple(sorted({n for n in _workloads().values() if n} - usable))
    if missing and missing != _missing:
        log.warning("search workloads not usable on every replica: %s", ", ".join(missing))
    _usable, _missing = usable, missing
    _slot_wait_known = version >= ADMISSION_TIMEOUT_SINCE and not _slot_wait_refused
