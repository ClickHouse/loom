"""The write hook and the read wrapper of the vector classes whose indexed base tables
share a graph table of the class (`classes.BASES`): code, conversations, entities,
tracker and other.

`write_rows` keeps a namespace's graph complete while its method is `hnsw`: a writer of
a base table sends the index rows of its batch before the batch itself, as memory's and
the documents' writers do. A failed index insert raises, so the batch is not written
and the write answers as a failed write does.

`nearest` runs a site's vector read under the scope's method. The site passes its own
statement as a closure (`Run`), with every filter, `FINAL` and liveness term where it
was: `nearest` calls it once over the whole scope for `exact` and `codes_first`, and
for `hnsw` over the keys the scope's graph proposes (`BaseSpec.key_restriction`), so
the base row decides what is served. A read that takes the rows of the namespace's
derived shadow too scans at full precision where the shadow's own method, its scope
`derived`, is `exact`. A page shorter than asked while the graph had more
to give asks the graph for four times the candidates, up to
`vector_index_candidate_ceiling`, while the share of its candidates the read kept says
the ceiling's would fill the page; else it scans. So a read whose terms keep a small
share of the scope's rows, such as one user's rows of a scope many users share, sends
one candidate read and one keyed read before its scan. The scan serves, and the graph
is not read, when:

- the read narrows the scope by filters of its own or spans scopes (`filtered`,
  `spans_scopes`): the graph would propose rows the read then drops;
- the graph is not built, no `ready` row vouches for it, a replica has not loaded it,
  or this process saw a read of it, or of the keys it proposed, fail in the last 30 s;
- the read asks for more rows than the ceiling, or its candidates would rescore more
  rows than the bound.

Each read notes its vector leg in the request's ledger row
(`request_work.note_vector_leg`): the method that ranked it (`exact` for a read the
shadow's `exact` took to full precision), why that is not the scope's own, and whether
its filters or the scopes it spans keep it from a graph whatever the method, as a graph
page its terms left short does. The threshold watch counts a scope's reads, and those a
graph would not serve, from these notes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from server.core import naming, request_work
from server.core.ch_errors import timed_out
from server.core.ch_writes import partition_blocks
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods, warm
from server.core.vectors.index import state as index_state
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.class_store import candidates
from server.core.vectors.index.classes import (
    BASES,
    CLASS_INDEXES,
    BaseSpec,
    item_key,
    key_values,
    scope_of,
    servable,
    version_of,
    width_of,
)
from server.settings import settings

log = logging.getLogger(__name__)

# The partition key of the class graph tables.
_PARTITION = ("org", "namespace", "embedding_model", "base", "scope")


class Run(Protocol):
    """A site's vector read: its statement over the whole scope (`keys` None), or over
    the rows of `keys` alone (`AND <BaseSpec.key_restriction>` with `{ck}` bound to
    them), at most `limit` rows nearest first, with the codes read first (`codes`, the
    site's `vector_search_settings`) or at full precision."""

    async def __call__(
        self, keys: list[Any] | None, limit: int, *, codes: bool
    ) -> list[dict[str, Any]]: ...


# --- The write hook ---


def index_row(base: str, row: Mapping[str, Any], version: int) -> dict[str, Any]:
    """The index row of a base row of `base` at `version`."""
    spec = BASES[base]
    identity = {
        c: str(row.get(c) or "-") if c in spec.identity else "-"
        for c in ("agent", "user_id", "session_id")
    }
    return {
        "org": row["org"],
        "namespace": row["namespace"],
        "embedding_model": row["embedding_model"],
        "base": base,
        "scope": scope_of(base, row),
        "item_key": item_key(base, row),
        "version": version,
        **identity,
        "embedding": row[spec.column],
    }


def index_rows(
    base: str, rows: Sequence[Mapping[str, Any]], targets: Mapping[str, tuple[str, int]]
) -> list[dict[str, Any]]:
    """The index rows of one org's base rows, for the namespaces `targets` names with the
    model and width each takes (`state.IndexTargets.own`, whose one build unit of a
    namespace is the whole of it): a live row of that model with a vector of that width
    and a version. A tombstone, an empty vector or a row of another model or width
    writes none."""
    spec = BASES[base]
    out: list[dict[str, Any]] = []
    for row in rows:
        target = targets.get(str(row["namespace"]))
        if target is None or str(row.get("embedding_model") or "") != target[0]:
            continue
        width = target[1]
        vector = row.get(spec.column) or ()
        if len(vector) != width or width_of(row) != width or not servable(base, row):
            continue
        if version := version_of(base, row):
            out.append(index_row(base, row, version))
    return out


async def write_rows(
    base: str, rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Send the index rows of a batch of `base` rows (`index_rows`) before the batch
    itself, each org's targets read from its cached state concurrently. An org whose
    state cannot be read takes none: the build's walk copies its rows. With the index
    turned off for the deployment no statement is sent. Each block of at most 100
    partitions is one committed insert that builds no graph (`INDEX_INSERT_SETTINGS`):
    a shared asynchronous flush could merge more partitions than one insert may span.
    Raises when an insert fails, so the caller's insert of the batch does not run."""
    if not rows or switched_off():
        return
    spec = BASES[base]
    index = CLASS_INDEXES[spec.cls]
    orgs = sorted({str(r["org"]) for r in rows})
    found = await asyncio.gather(*(index_state.index_targets(index, org) for org in orgs))
    out: list[dict[str, Any]] = []
    for org, targets in zip(orgs, found, strict=True):
        if targets is not None:
            of_org = {ns: target for (ns, _), target in targets.own.items()}
            out += index_rows(base, [r for r in rows if r["org"] == org], of_org)
    if not out:
        return
    client = ch or _default_client()
    for block in partition_blocks(out, lambda r: tuple(r[c] for c in _PARTITION)):
        try:
            await client.insert(index.index_table, block, settings=vi.INDEX_INSERT_SETTINGS)
        except Exception as e:
            log.warning(
                "class vector index insert failed for %s, base %s, namespace %s: %s",
                spec.cls,
                base,
                log_value(str(block[0]["namespace"])),
                type(e).__name__,
            )
            raise


# --- The read wrapper ---

# The partitions this process does not read for `INDEX_SKIP_SECONDS`, by (index table,
# org, namespace, base table, scope).
_skips: TtlCache[tuple[str, str, str, str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="vector.class_index_skips", maxsize=10_000
)


def reset_caches() -> None:
    """Tests only."""
    _skips.clear()


def _codes(method: methods.MethodState) -> bool:
    """Whether a scan of the scope reads the codes first: unless its method is `exact`.
    A class whose base column carries no codec reads `codes_first` as `exact`; its scans
    still ask, and each site's settings read the codes of a column that carries them."""
    return method.serving != "exact" or methods.class_scan(method.cls) == "exact"


async def _servable_graph(
    spec: BaseSpec, org: str, namespace: str, *, scope: str, model: str, width: int, limit: int
) -> tuple[vi.IndexState | None, str]:
    """The state of the namespace's index when its graph may serve a read of `limit`
    rows of the scope, with ''; else None, with why the scan serves (`vi.SKIP_REASONS`)."""
    index = CLASS_INDEXES[spec.cls]
    verified = await index_state.verified_states(index, org)
    # A class index builds each namespace as one unit, of scope '', whatever its reads'
    # scopes.
    unit = (namespace, "")
    if verified is None or unit not in verified.states:
        return None, vi.SKIP_UNVERIFIED
    if why := verified.refusal(namespace, model=model, width=width):
        return None, why
    if (index.index_table, org, namespace, spec.table, scope) in _skips:
        return None, vi.SKIP_FAILED
    if limit > settings.vector_index_candidate_ceiling:
        return None, vi.SKIP_PAGE_SIZE
    state = verified.states[unit]
    if not warm.is_warm(state.detail, await warm.replicas()):
        return None, vi.SKIP_COLD
    return state, ""


async def nearest(
    base: str,
    org: str,
    namespace: str,
    *,
    model: str,
    vector: Sequence[float],
    limit: int,
    run: Run,
    scope: str = "",
    filtered: bool = False,
    spans_scopes: bool = False,
    shadow: bool = False,
    max_distance: float | None = None,
    size: Callable[[list[dict[str, Any]]], int] = len,
    enough: Callable[[list[dict[str, Any]]], bool] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows `run` reads for the `limit` nearest of `base` in the namespace's `scope`,
    under the scope's method (module docstring). `shadow`: the read takes the rows of the
    namespace's derived shadow too, so its scan reads at full precision where the
    shadow's own method is `exact`. `max_distance`: the read keeps no row farther, so a
    graph whose candidates pass it has given every row the read can keep.
    `size`: how much of `limit` a page holds, for a read whose `limit` counts something
    other than rows; by default its rows. `enough`: whether a page over the graph's
    candidates is complete; by default one of `limit`. An unreadable state serves the
    class's scan."""
    spec = BASES[base]
    index = CLASS_INDEXES[spec.cls]
    method = await methods.method_for(org, namespace, spec.cls, scope, spec=index)
    # Whether the shadow's own method lets the scan read the codes first: where it does
    # not, the scan ranks every row it reads at full precision.
    shadow_codes = not shadow or _codes(
        await methods.method_for(org, naming.shadow_of(namespace), spec.cls, spec=index)
    )
    # Why a graph could not serve the read whatever the scope's method.
    would = vi.SKIP_FILTERED if filtered or spans_scopes else None

    def note(ranked: str, skipped: str | None, would_skip: str | None) -> None:
        request_work.note_vector_leg(namespace, spec.cls, scope, ranked, skipped, would_skip)

    if method.serving != "hnsw":
        ranked = method.serving if shadow_codes else "exact"
        note(ranked, method.graph_skip() if method.configured == "hnsw" else None, would)
        return await run(None, limit, codes=shadow_codes and _codes(method))
    scan = methods.class_scan(spec.cls) if shadow_codes else "exact"
    if filtered or spans_scopes or switched_off():
        note(scan, would, would)
        return await run(None, limit, codes=shadow_codes)
    state, why = await _servable_graph(
        spec, org, namespace, scope=scope, model=model, width=len(vector), limit=limit
    )
    if state is None:
        note(scan, why, None)
        return await run(None, limit, codes=shadow_codes)
    ceiling = settings.vector_index_candidate_ceiling
    count = min(vi.candidate_count(limit, settings.vector_hnsw_rescore_multiplier), ceiling)
    why = vi.SKIP_MERGING
    while vi.rescored_by(state.rescored_rows(), count) < vi.RESCORING_BOUND_ROWS:
        found: list[dict[str, Any]] | None = None
        try:
            found = await candidates(
                spec.cls,
                base,
                org,
                namespace,
                scope=scope,
                model=model,
                vector=vector,
                count=count,
                candidate_list=max(settings.vector_hnsw_ef_search, count),
                seconds=settings.vector_index_read_timeout_ms / 1000,
                ch=ch,
            )
            keys = [str(r["item_key"]) for r in found]
            rows = await run(key_values(base, keys), limit, codes=False) if keys else []
        except Exception as e:  # noqa: BLE001 — a failed graph or keyed read is answered by the scan
            # A key that does not decode, or a keyed read that fails, says nothing of
            # whether the graph is loaded.
            if found is None and timed_out(e):
                warm.note_read_timeout(index.index_name)
            log.warning(
                "class vector index read failed for org %s; its scope is scanned: %s",
                log_value(org),
                error_summary(e),
            )
            _skips.put((index.index_table, org, namespace, base, scope), True)
            why = vi.SKIP_FAILED
            break
        full = sum(int(r["n"]) for r in found) >= count
        beyond = max_distance is not None and any(
            float(r["distance"]) > max_distance for r in found
        )
        held = size(rows)
        complete = enough(rows) if enough is not None else held >= limit
        if complete or not full or beyond:
            note("hnsw", None, None)
            return rows
        # The read's terms left the page short: from here on, a read the graph does not serve.
        why = vi.SKIP_FILTERED
        # At the share of the candidates this page kept, the ceiling's would leave it short.
        if count >= ceiling or held * ceiling < limit * count:
            break
        count = min(count * 4, ceiling)
    note(scan, why, why if why == vi.SKIP_FILTERED else None)
    return await run(None, limit, codes=shadow_codes)
