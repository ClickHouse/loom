"""procedure.* handlers: add, match, list, record_run, evolve, revise, fork, locate.

A procedure is a memory row under `procedure_<slug>` whose value holds the
situation, steps and graph (server/memory/api/models_procedure.py has the wire
models). Reads and writes go through the memory plane's handlers; the run
ledger and the evolve gate's statistics live in memory.app.procedure_ledger.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, NamedTuple

import pydantic

from server.core import label_scope, request_work
from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError, ValidationError
from server.core.ifc import UNTRUSTED_CLASSES
from server.core.naming import named
from server.core.principals import in_org, subject_in
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.api.models_crud import MemoryGetInput, MemoryListInput, MemorySetInput
from server.memory.api.models_procedure import (
    ProcedureAddInput,
    ProcedureAddOutput,
    ProcedureListInput,
    ProcedureListOutput,
    ProcedureLocateInput,
    ProcedureLocateOutput,
    ProcedureMatchInput,
    ProcedureMatchOutput,
    ProcedureRecordRunInput,
    ProcedureRecordRunOutput,
    ProcedureStatus,
    _ProcedureMatch,
    _ProcedureSummary,
)
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.serve_line import OUT_OF_LINE_SLACK, UNSETTLED_SLACK
from server.memory.app.stack import recall_guidance_for_rows
from server.memory.domain import fact_scope
from server.memory.domain.pack_rule import PackRule, rule_of
from server.memory.domain.procedural_contract import PROCEDURAL_TYPE
from server.memory.domain.procedure_evidence import failure_lcb, two_axis_score
from server.memory.domain.procedure_graph import (
    COUNT_MAX,
    MAX_NODES,
    MAX_RUNS_KEPT,
    GraphValidationError,
    ProcedureGraph,
    RunTrace,
    check_counts,
    localize,
    normalize_graph,
    render_local_context,
    steps_to_graph,
    utility_from_stats,
    within_stored_bound,
)
from server.memory.domain.provenance import fenced_class, is_declarable, strictest_of
from server.memory.domain.search_sql import EMBEDDINGS
from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX, SENSITIVITY_TAG_PREFIX
from server.memory.domain.trust import row_content_sha256
from server.observability import degradations
from server.observability.metrics import record_memory_drop

log = logging.getLogger(__name__)
# The fields Loom writes on a quarantine mark and on a revision its gate rejected that a
# match serves as the row holds them, each with the type Loom writes there.
_QUARANTINE_FIELDS: dict[str, type] = {"at": str, "strikes": int, "reason": str}
_REJECTED_FIELDS: dict[str, type] = {"revision": int, "digest": str, "reason": str}
_STATUS_RANK: dict[str, int] = {
    "template": 0,
    "exercised": 0,
    "authored": 0,
    "candidate": 1,
    "quarantined": 2,
}


# not a setting: fixed by the documented trust rule (Procedures and learnings) —
# a machine-mined candidate needs at least two positive runs to become exercised.
_MINED_ADMIT_MIN_OK = 2
# not a setting: fixed by the documented trust rule (Procedures and learnings) —
# Beta posterior failure lower confidence bound cutoff for mined candidate promotion.
_MINED_ADMIT_MAX_FAILURE_LCB = 0.25


def _procedure_status(value: dict[str, Any]) -> ProcedureStatus:
    """template > exercised > authored (registered by a caller, no runs yet) >
    candidate (machine-mined, not yet proven). Only the candidate tier is
    demoted: an unvalidated machine-written prior is the one thing the evidence
    says can make an agent worse than no procedure. A mined procedure graduates
    from candidate to exercised only with positive run evidence (at least
    `_MINED_ADMIT_MIN_OK` successful runs and `failure_lcb` below
    `_MINED_ADMIT_MAX_FAILURE_LCB`), counting only bounded integer run counts
    (`_run_counts`) so guidance paths agree with `procedure.match`. Authored
    procedures read only `total` and never inspect `ok`."""
    if isinstance(value.get("quarantined"), dict):
        # Struck out: its last runs all failed. Excluded from
        # match unless asked for; a success on record lifts it.
        return "quarantined"
    if bool(value.get("template", False)):
        return "template"
    stats = value.get("run_stats") or {}
    if "mined" in (value.get("tags") or []):
        counts = _run_counts(stats)
        mined_total = counts["total"]
        mined_ok = min(mined_total, counts["ok"])
        if (
            mined_ok >= _MINED_ADMIT_MIN_OK
            and failure_lcb(mined_total, mined_ok) < _MINED_ADMIT_MAX_FAILURE_LCB
        ):
            return "exercised"
        return "candidate"
    total = int(stats.get("total", 0) or 0)
    if total > 0:
        return "exercised"
    return "authored"


_PROCEDURE_KEY_PREFIX = "procedure_"
_PROCEDURE_TAG = "procedure"


def _row_class(row: Any) -> str:
    """The class the text of a procedure's `row` is read by, which the answer built from
    it names so the prompt fence can read it: the class the row names, and `imported` for
    one that names none or a class Loom does not know (`provenance.fenced_class`)."""
    return fenced_class(row.source_class)


def _write_back_class(read_as: str) -> str | None:
    """The class a write over a procedure's row declares, so the version it writes is read
    by the class the row was (`read_as`) and not by the class of that write: `read_as`
    where a request may declare it (`provenance.is_declarable`), and none for any other
    row, whose version stores the class of the write itself: `asserted` unless its trace
    implies another (`provenance.source_class_for`)."""
    return read_as if is_declarable(read_as) else None


# not a setting: the largest revision the run ledger's `revision` column stores
_REVISION_MAX = 2**32 - 1


def next_revision(revision: int) -> int:
    """The revision a write stores after `revision`: the next number, and `revision`
    itself at the largest the run ledger stores (`_REVISION_MAX`), so a revision a write
    stores is one every read serves as the row holds it (`served_revision`)."""
    return min(_REVISION_MAX, revision + 1)


def _whole(held: Any, least: int, most: int) -> bool:
    """Whether `held` is an integer from `least` to `most`. A boolean is no integer."""
    return isinstance(held, int) and not isinstance(held, bool) and least <= held <= most


def _integer(held: Any, least: int, most: int) -> int:
    """`held` where it is an integer from `least` to `most` (`_whole`), and `least` for
    anything else."""
    return held if _whole(held, least, most) else least


def served_strings(held: Any) -> list[str]:
    """The strings of the list `held` is, and none for anything that is no list."""
    return [s for s in held if isinstance(s, str)] if isinstance(held, list) else []


def _mapping(held: Any) -> dict[str, Any]:
    """The mapping `held` is, and an empty one for anything else."""
    return dict(held) if isinstance(held, dict) else {}


def _length(held: Any) -> int:
    """The length of the list `held` is, and 0 for anything that is no list."""
    return len(held) if isinstance(held, list) else 0


def _run_counts(stats: Any) -> dict[str, int]:
    """The `{total, ok}` counts a procedure's value holds at `stats`, and nothing else of
    it: an answer serves no other key a row holds there, and a count that is no integer
    from 0 to the largest a 64-bit integer holds (`COUNT_MAX`) as 0."""
    held = stats if isinstance(stats, dict) else {}
    return {k: _integer(held.get(k), 0, COUNT_MAX) for k in ("total", "ok")}


def served_revision(value: dict[str, Any]) -> int:
    """The revision a procedure's `value` serves under: the integer it holds, from 1 to
    the largest the run ledger stores (`_REVISION_MAX`), and 1 for anything else."""
    return _integer(value.get("revision"), 1, _REVISION_MAX)


def _status_of(value: dict[str, Any], run_stats: dict[str, int]) -> ProcedureStatus:
    """The status of a procedure's `value` by the counts an answer serves (`run_stats`),
    so the status and the counts name one total. `mined` is read from the `tags` the row
    holds as a list, a string or an object, as the use guidance reads them
    (`sql.PROCEDURE_GUIDANCE_FIELDS`), so a row that names it in a string or an object
    stays a candidate though its answer serves no tags; `tags` of another type name none."""
    held = value.get("tags")
    tags = held if isinstance(held, list | str | dict) else []
    return _procedure_status(value | {"run_stats": run_stats, "tags": tags})


def _agent_of(name: Any) -> str | None:
    """The agent `name` names, as the per-agent counts are keyed: stripped, and none for
    one that is no text or names no agent (`naming.named`: empty, `-` or `*`)."""
    return named(name.strip(), wildcard=True) if isinstance(name, str) else None


def _agent_counts(value: dict[str, Any]) -> dict[str, dict[str, int]]:
    """The run counts a procedure's `value` holds per agent, as an answer serves them: the
    two counts (`_run_counts`) under each key that names an agent as the fold writes it
    (`_agent_of`), and no other entry."""
    held = value.get("run_stats_by_agent")
    if not isinstance(held, dict):
        return {}
    return {
        agent: _run_counts(counts)
        for agent, counts in held.items()
        if _agent_of(agent) == agent and isinstance(counts, dict)
    }


def _match_agent_counts(
    by_agent: dict[str, dict[str, int]], read_as: str, agent: str
) -> dict[str, dict[str, int]]:
    """The per-agent counts (`_agent_counts`) a match of a row read by the class `read_as`
    serves: every entry, and for a class the prompt fence marks (`ifc.UNTRUSTED_CLASSES`)
    the calling `agent`'s alone, if the row holds one. The mapping's keys are names the
    row holds, served as they are, so the one key a copied row's match serves is the name
    the call sent."""
    if read_as not in UNTRUSTED_CLASSES:
        return by_agent
    return {agent: by_agent[agent]} if agent in by_agent else {}


def _own_fields(held: dict[str, Any], kinds: dict[str, type]) -> dict[str, Any]:
    """The fields of `held` that `kinds` names, each where it holds the type Loom writes
    there (a boolean is no integer): no other key, and no value of another type."""
    return {
        k: held[k]
        for k, kind in kinds.items()
        if isinstance(held.get(k), kind) and not isinstance(held[k], bool)
    }


def _rejected_revision(held: dict[str, Any]) -> dict[str, Any]:
    """A revision the gate rejected, as a match serves it and a refusal names it: the
    revision number, digest and reason Loom wrote, the two run counts of each side and the
    steps, and no other key the row holds there."""
    return {
        **_own_fields(held, _REJECTED_FIELDS),
        "before": _run_counts(held.get("before")),
        "after": _run_counts(held.get("after")),
        "steps": served_strings(held.get("steps")),
    }


def rejected_revisions(value: dict[str, Any]) -> list[dict[str, Any]]:
    """Each revision the gate rejected that a procedure's `value` holds
    (`_rejected_revision`)."""
    held = value.get("rejected")
    entries = held if isinstance(held, list) else []
    return [_rejected_revision(r) for r in entries if isinstance(r, dict)]


def served_graph(value: dict[str, Any]) -> ProcedureGraph | None:
    """The graph a procedure's `value` holds, read through the graph's model, or none for
    a value that holds no graph, one the model refuses, one with a number no answer
    serves, which a write refuses in a caller's graph too (`check_counts`), or one of
    more nodes or edges than a procedure write and the folds over it leave
    (`within_stored_bound`). The two lengths are read first, so the model reads no node
    or edge of a graph past them."""
    held = value.get("graph")
    listed = _mapping(held)
    if not within_stored_bound(_length(listed.get("nodes")), _length(listed.get("edges"))):
        return None
    try:
        graph = ProcedureGraph.model_validate(held)
        check_counts(graph)
    except (pydantic.ValidationError, GraphValidationError):
        return None
    return graph


def _walked_graph(value: dict[str, Any]) -> ProcedureGraph | None:
    """The graph `procedure.locate` and a write over the row walk: the one a procedure's
    `value` holds (`served_graph`) and, for a value that holds none, the linear graph of
    its steps. None where the graph it holds cannot be read, where its steps are more
    than a stored graph holds nodes (`MAX_NODES`), or where the graph's model refuses its
    steps (one longer than a node's text)."""
    if value.get("graph") is not None:
        return served_graph(value)
    steps = served_strings(value.get("steps"))
    # The linear graph of the steps holds a node for each.
    if len(steps) > MAX_NODES:
        return None
    try:
        return steps_to_graph(steps)
    except GraphValidationError:
        return None


def _are_revision_numbers(held: Any) -> bool:
    """Whether `held` is null or a list of revision numbers, each an integer a read
    serves as the row holds it (`served_revision`), and of no more than a write keeps
    (`procedure_evolve.MAX_REVISIONS_KEPT`): an evolve's ledger read binds every number
    of a revision under test's list, and a revise copies a baseline's list there."""
    from server.memory.app.procedure_evolve import MAX_REVISIONS_KEPT

    return held is None or (
        isinstance(held, list)
        and len(held) <= MAX_REVISIONS_KEPT
        and all(_whole(r, 1, _REVISION_MAX) for r in held)
    )


def _under_test_as_written(held: Any) -> bool:
    """Whether `held` is a `pending_revision` a write reads with no conversion: an object
    and, where it names the accepted revision it is judged against (`prior_revision`; a
    record without it counts as none, `procedure_evolve.pending_revision`), one that
    holds a revision number there, revision numbers in `same_graph_revisions`
    (`_are_revision_numbers`), strings in `steps` and, in `graph`, a graph the reads
    serve (`served_graph`, so its counts and its size are checked as a stored graph's
    are). Each of the last three holds nothing where it is null."""
    if not isinstance(held, dict):
        return False
    if "prior_revision" not in held:
        return True
    steps = held.get("steps")
    return (
        _whole(held["prior_revision"], 1, _REVISION_MAX)
        and _are_revision_numbers(held.get("same_graph_revisions"))
        and (steps is None or (isinstance(steps, list) and served_strings(steps) == steps))
        and (held.get("graph") is None or served_graph(held) is not None)
    )


def _revisions_as_written(held: Any) -> bool:
    """Whether `held` is a list of objects that each hold a revision number at
    `revision`, as a revise appends them to `revisions`."""
    return isinstance(held, list) and all(
        isinstance(r, dict) and _whole(r.get("revision"), 1, _REVISION_MAX) for r in held
    )


def _rejected_as_written(held: Any) -> bool:
    """Whether `held` is a list of objects, as the gate appends them to `rejected`: a
    read serves of each the fields Loom writes there (`_rejected_revision`)."""
    return isinstance(held, list) and all(isinstance(r, dict) for r in held)


def _runs_as_written(held: Any) -> bool:
    """Whether `held` is a list of run traces the trace's model takes, as a fold reads
    `runs`, and of no more than a fold keeps (`MAX_RUNS_KEPT`): the length is read first,
    so a check validates no more entries than that."""
    if not isinstance(held, list) or len(held) > MAX_RUNS_KEPT:
        return False
    try:
        for run in held:
            RunTrace.model_validate(run)
    except pydantic.ValidationError:
        return False
    return True


def _baseline_as_written(held: Any) -> bool:
    """Whether `held` is a `baseline_revision` a revise reads with no conversion: an
    object whose `revisions` are revision numbers (`_are_revision_numbers`)."""
    return isinstance(held, dict) and _are_revision_numbers(held.get("revisions"))


def _is_watermark(held: Any) -> bool:
    """Whether `held` is a timestamp as the run ledger prints one
    (`procedure_ledger.format_ts`), which a fold stores as `ledger_folded_through`, or
    the empty string, which holds no watermark as null holds none: the ledger reads bind
    it as the epoch and every run's timestamp compares after it. The ledger reads bind a
    watermark as a timestamp and a fold compares it with a run's as text, so no other
    spelling of a time is one, nor a year of fewer than four digits, which not every
    platform prints alike."""
    from server.memory.app.procedure_ledger import format_ts

    if held == "":
        return True
    if not isinstance(held, str):
        return False
    try:
        at = datetime.strptime(held, "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        return False
    return at.year >= 1000 and held == format_ts(at)


# Each bookkeeping record a write reads off a procedure's row, with the check that the
# row holds it in the shape Loom writes: what the write then reads with no conversion
# that can fail.
_RECORD_CHECKS: dict[str, Callable[[Any], bool]] = {
    "pending_revision": _under_test_as_written,
    "revisions": _revisions_as_written,
    "rejected": _rejected_as_written,
    "runs": _runs_as_written,
    "baseline_revision": _baseline_as_written,
    "ledger_folded_through": _is_watermark,
}


def _unread_fields(value: dict[str, Any], walked: ProcedureGraph | None) -> list[str]:
    """The fields of a procedure's `value` a read serves by a default, because the row
    holds them in another shape than Loom writes: each of `revision`, `steps`, `tags` and
    `metadata` the row holds (null holds nothing) that its reader does not return as the
    row holds it, and, where no graph can be walked (`walked`, as `_walked_graph` reads
    the value, is none), the `graph` the row holds or the `steps` of a row that holds
    none. After them, each bookkeeping record a write reads that the row holds in another
    shape (`_RECORD_CHECKS`; null holds nothing). Each field and record is named once."""
    reads: dict[str, Any] = {
        "revision": served_revision(value),
        "steps": served_strings(value.get("steps")),
        "tags": served_strings(value.get("tags")),
        "metadata": _mapping(value.get("metadata")),
    }
    fields = [
        name
        for name, read in reads.items()
        if value.get(name) is not None and (type(value[name]), value[name]) != (type(read), read)
    ]
    unwalked = "graph" if value.get("graph") is not None else "steps"
    if walked is None and unwalked not in fields:
        fields.append(unwalked)
    return fields + [
        name
        for name, as_written in _RECORD_CHECKS.items()
        if value.get(name) is not None and not as_written(value[name])
    ]


def _unreadable(fields: list[str]) -> ValidationError:
    """The 422 `procedure_unreadable` of a write over a procedure whose row holds
    `fields` in another shape than Loom writes. It names the fields and repeats none of
    the row's text. It names no next step, since none holds for every such row: a key no
    name makes (`_procedure_memory_key`) is not one `procedure.add` writes, and a copied
    row written again by `procedure.add` is stored as the caller's own text."""
    listed = ", ".join(f"`{name}`" for name in fields)
    return ValidationError(
        f"the stored procedure cannot be read: it holds {listed} in another shape than Loom writes",
        reason="procedure_unreadable",
        fields=fields,
    )


def refuse_unreadable(value: dict[str, Any]) -> ProcedureGraph:
    """Refuse a write over a procedure's `value` that holds a field or a bookkeeping
    record in another shape than Loom writes (`_unread_fields`), whichever it is: no
    version is written over a row the reads serve by a default, and a write reaches no
    conversion of a record before this refusal. Answers the graph the write walks
    (`_walked_graph`)."""
    walked = _walked_graph(value)
    fields = _unread_fields(value, walked)
    if walked is None or fields:
        raise _unreadable(fields)
    return walked


def _procedure_memory_key(name: str) -> str:
    import hashlib
    import re

    slug = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")[:96]
    if not slug:
        # A name with no ASCII letter or digit ("日本の手順") leaves no slug;
        # a digest of it keeps two such names off one shared key.
        slug = hashlib.sha256(name.strip().lower().encode()).hexdigest()[:16]
    return f"{_PROCEDURE_KEY_PREFIX}{slug}"


async def handle_procedure_add(input: ProcedureAddInput) -> ProcedureAddOutput:
    from server.memory.app.write import handle_memory_set

    memory_key = _procedure_memory_key(input.name)
    # Every procedure gets a graph substrate: use the caller's graph when given
    # (validated), else synthesise a linear graph from `steps`.
    try:
        graph = (
            normalize_graph(input.graph) if input.graph is not None else steps_to_graph(input.steps)
        )
    except GraphValidationError as e:
        raise ValidationError(f"invalid procedure graph: {e}") from e
    # `situation` first so it dominates the dict's embedding signal.
    value = {
        "situation": input.situation,
        "name": input.name,
        "steps": input.steps,
        "tags": list(input.tags),
        "metadata": dict(input.metadata),
        "graph": graph.model_dump(),
        "run_stats": {"total": 0, "ok": 0},
        "runs": [],
        "template": False,
        "revision": 1,
    }
    set_in = MemorySetInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        memory_key=memory_key,
        value=value,
        memory_type=PROCEDURAL_TYPE,
        tags=[_PROCEDURE_TAG, *input.tags],
    )
    result = await handle_memory_set(set_in)
    return ProcedureAddOutput(
        memory_key=memory_key,
        memory_id=str(result.memory_id),
        version=int(result.version),
    )


async def _load_key_embeddings(
    org: str, keys_by_ns: dict[str, list[str]]
) -> dict[tuple[str, str], list[float]]:
    """Key-axis vectors of the candidate procedure rows (memory.set writes them), by the
    namespace a hit names (`label_scope.present`: the target of a row stored in its
    shadow) and key. One read, bounded by top_k, of the rows the request's label
    condition and read scope admit, as the search that found the candidates read them: a
    key's vector is its newest such row's, and a row the reader's labels hide, or another
    user's row under a token bound to one user, answers for none. A key whose rows hold
    no key vector is missing from the result. A key without its writer is no prefix of the
    sort key past the namespace, so the read scans the namespaces by their names and holds
    the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    from server.core.ch import get_client

    keys = sorted({k for ks in keys_by_ns.values() for k in ks})
    params: dict[str, Any] = {"org": org, "keys": keys}
    # The read scope tests a row's identity, the same for every version of it.
    scoped = scope_and(request_scope(), params)
    label = await label_scope.scope(org, keys_by_ns.keys())
    await request_work.withhold_store_parts_under(org, label)
    sql = label_scope.fill(
        f"""
        SELECT namespace, memory_key,
               memory_key_embedding     AS key_embedding,
               memory_key_embedding_dim AS key_dim
        FROM loom.memory_embeddings FINAL
        PREWHERE org = {{org:String}} AND /*key*/ AND memory_key IN {{keys:Array(String)}}{scoped}
        WHERE /*label*/
          AND memory_type = 'procedural'
          AND tombstoned_at IS NULL
          AND memory_key_embedding_dim > 0
        ORDER BY version DESC
        LIMIT 1 BY namespace, memory_key
        """,
        label,
        params,
        table=EMBEDDINGS,
    )
    rows = await get_client().query_all(sql, params)
    out: dict[tuple[str, str], list[float]] = {}
    for r in rows:
        emb = list(r.get("key_embedding") or [])
        ident = (label_scope.present(str(r.get("namespace"))), str(r.get("memory_key")))
        if emb and int(r.get("key_dim") or 0) == len(emb) and ident not in out:
            out[ident] = [float(x) for x in emb]
    return out


async def _goal_similarities(
    org: str, goal: str, keys_by_ns: dict[str, list[str]]
) -> dict[tuple[str, str], float]:
    """Cosine of the goal against each candidate's key axis. A failure to
    read vectors or embed the goal degrades to single-axis matching rather
    than failing the match."""
    from server.embedding.bound import fit_search_query
    from server.embedding.embedder import get_embedder
    from server.llm import embedding_route
    from server.llm.embedding_route import Reads
    from server.memory.domain.procedure_evidence import cosine

    try:
        embedder = get_embedder()
        with embedding_route.reading(Reads.of(org, keys_by_ns)):
            goal_vec = await embedder.embed(await fit_search_query(embedder, goal))
        key_vecs = await _load_key_embeddings(org, keys_by_ns)
    except Exception as err:  # the match runs on the situation axis alone
        degradations.partial("procedure.match", "goal_axis_dropped", err)
        log.warning(
            "procedure.match: goal axis unavailable, matching on situation only", exc_info=True
        )
        return {}
    sims: dict[tuple[str, str], float] = {}
    for ident, vec in key_vecs.items():
        c = cosine(goal_vec, vec)
        if c is not None:
            sims[ident] = round(c, 6)
    return sims


async def _procedure_rows(
    input: ProcedureMatchInput | ProcedureListInput, keys_by_ns: dict[str, list[str]]
) -> dict[tuple[str, str], Any]:
    """The live rows of the candidate keys whose value is a dict, by (namespace, key).

    A 'high' row is never a candidate: the locate leaves it out, so under the wildcard
    agent the plain row the search matched answers, and no key read is audited."""
    import server.memory.store as memory_repo
    from server.memory.app.read_receipts import note_row

    rows: dict[tuple[str, str], Any] = {}
    for ns, keys in keys_by_ns.items():
        identity = memory_repo.Identity(
            org=input.org,
            namespace=ns,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
        )
        try:
            found = await memory_repo.get_many_by_keys(
                identity, keys, scope=request_scope(), exclude_high_sensitivity=True
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable namespace drops its candidates, not the match
            degradations.partial("procedure", "rows_unread", exc)
            continue
        for row in found:
            if isinstance(row.value, dict):
                rows[(ns, row.memory_key)] = row
                note_row(row)  # the body a match is built from
    return rows


def _served(rows: dict[tuple[str, str], Any], rule: PackRule) -> dict[tuple[str, str], Any]:
    """`rows` less the ones a pack or the stack would not serve. The search left out another
    repository's rows, but under the wildcard agent the row read for the body can be another
    writer's of the same key."""
    kept = {k: r for k, r in rows.items() if rule.serves(r)}
    if dropped := len(rows) - len(kept):
        record_memory_drop(stage=fact_scope.DROP_STAGE, reason="procedures", n=dropped)
    return kept


async def handle_procedure_match(input: ProcedureMatchInput) -> ProcedureMatchOutput:
    """Top-K procedures by situation similarity (and goal similarity when a
    goal is given), each with its full body. Called for an automatic surface
    (`_serve_line`), it leaves out a procedure nobody decided and one its row keeps for
    another session, branch, person or repository, judged on the row read for its body, and
    reads a few more so that the next one takes the place. A `page` serves the procedures a
    reply budget cut from an earlier answer, with no search (`_procedures_page`)."""
    from server.memory.app import search as _search
    from server.memory.app.search.scoring import one_per_key, per_key_fetch

    if input.page:
        return await _procedures_page(input)
    want = input.top_k + (UNSETTLED_SLACK + OUT_OF_LINE_SLACK if rule_of(input) else 0)
    search_out = await _search.handle_memory_search(_procedure_search(input, per_key_fetch(want)))
    hits = one_per_key(search_out.results, input.namespace, want)
    goal_sims: dict[tuple[str, str], float] = {}
    keys_by_ns = _keys_by_namespace(input, hits)
    if input.goal and keys_by_ns:
        goal_sims = await _goal_similarities(input.org, input.goal, keys_by_ns)
    out = await _matched(input, hits, goal_sims)
    out._stale_dropped = search_out.stale_dropped
    return out


def _procedure_search(input: ProcedureMatchInput, top_k: int) -> MemorySearchInput:
    """The search for the procedures whose situation is nearest the input's."""
    search = MemorySearchInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        query=input.situation,
        memory_type=PROCEDURAL_TYPE,
        tags=list(input.tags),
        top_k=top_k,
        namespace_scope=input.namespace_scope,
        search_mode="semantic",
        recipe="fast",
        hyde=False,
        auto_touch=False,
        # With a goal, the situation must score against the situation axis
        # alone — the key axis carries the name and is scored by the goal.
        key_axis=False if input.goal else None,
        exclude_stale=input._exclude_stale,
    )
    search._repo_tags = input._repo_tags
    return search


def _keys_by_namespace(input: ProcedureMatchInput, hits: list[Any]) -> dict[str, list[str]]:
    keys_by_ns: dict[str, list[str]] = {}
    for hit in hits:
        keys_by_ns.setdefault(hit.namespace or input.namespace, []).append(hit.memory_key)
    return keys_by_ns


async def _procedures_page(input: ProcedureMatchInput) -> ProcedureMatchOutput:
    """The procedures of the page `input.page` names, which a reply budget's cut parked:
    each parked hit the caller reads now (`search_pages.read_op_page`) matched again from
    its procedure's row read by key, with the goal similarity the cut parked beside it,
    and no search. An unknown or expired page answers none, and says so in `degraded`."""
    from server.memory.app import search_pages

    page = await search_pages.read_op_page(
        "procedure.match",
        input.org,
        input.namespace,
        input.page,
        _procedure_search(input, input.top_k),
    )
    if page is None:
        search_pages.note_page_expired("procedure.match")
        return ProcedureMatchOutput(matches=[])
    goal_sims = {
        (str(ns), str(key)): float(sim) for ns, key, sim in page.page.get(GOAL_SIMILARITY) or []
    }
    out = await _matched(input, page.hits, goal_sims)
    out._page_notes = page.notes
    return out


# The page key under which a cut of a match with a goal parks each left-out procedure's
# goal similarity, `[namespace, memory_key, similarity]`: a page reads the procedure again
# by key but embeds no goal.
GOAL_SIMILARITY = "goal_similarity"


def parked_goal_similarity(result: Any, kept: int) -> dict[str, Any]:
    """The goal similarity of each match a cut of `result` leaves out after the first
    `kept`, as a page keeps it (`GOAL_SIMILARITY`); nothing for a match with no goal."""
    sims = [
        [m.namespace, m.memory_key, m.goal_similarity]
        for m in result.matches[kept:]
        if m.goal_similarity is not None
    ]
    return {GOAL_SIMILARITY: sims} if sims else {}


async def _matched(
    input: ProcedureMatchInput, hits: list[Any], goal_sims: dict[tuple[str, str], float]
) -> ProcedureMatchOutput:
    """The matches of the search `hits`, each built from its procedure's row read by key,
    by status tier and then fused score, with the hit each was read from (`_hits`). For an
    automatic surface, of the best `top_k` hits whose row it serves."""
    u_weight = float(input.utility_weight or 0.0)
    rows_by_key = await _procedure_rows(input, _keys_by_namespace(input, hits))
    if rule := rule_of(input):
        rows_by_key = _served(rows_by_key, rule)
        served = [h for h in hits if (h.namespace or input.namespace, h.memory_key) in rows_by_key]
        hits = served[: input.top_k]

    matches: list[_ProcedureMatch] = []
    matched: list[Any] = []
    guidance_rows: list[dict[str, Any]] = []
    for hit in hits:
        row = rows_by_key.get((hit.namespace or input.namespace, hit.memory_key))
        value = row.value if row is not None else {}
        if row is None or not isinstance(value, dict) or "steps" not in value:
            continue
        is_template = bool(value.get("template", False))
        if input.templates_only and not is_template:
            continue
        run_stats = _run_counts(value.get("run_stats"))
        status = _status_of(value, run_stats)
        if status == "candidate" and not input.include_candidates:
            continue
        if status == "quarantined" and not input.include_quarantined:
            continue
        # The row's fields are served in Loom's own shape: the graph through its model,
        # of the other objects the fields Loom writes there, and the default of a field
        # the row holds in another shape.
        graph = served_graph(value)
        nodes = graph.nodes if graph is not None else []
        fail_prone_steps = [n.text or n.id for n in nodes if n.fail_prone]
        overlap = 0.0
        if input.recent_tools:
            tools = {(n.tool or n.id).lower() for n in nodes}
            wanted = {t.lower() for t in input.recent_tools if t}
            overlap = len(wanted & tools) / len(wanted) if wanted else 0.0
        # Ledger-proven utility: pure function of the folded
        # run_stats, so an unrun procedure scores exactly its similarity.
        utility = utility_from_stats(run_stats["total"], run_stats["ok"])
        goal_sim = goal_sims.get((hit.namespace or input.namespace, hit.memory_key))
        axes = two_axis_score(float(hit.similarity), goal_sim)
        by_agent = _agent_counts(value)
        source_class = _row_class(row)
        mark = value.get("quarantined")
        matched.append(hit)
        matches.append(
            _ProcedureMatch(
                name=str(value.get("name", hit.memory_key.replace(_PROCEDURE_KEY_PREFIX, ""))),
                situation=str(value.get("situation", "")),
                steps=served_strings(value.get("steps")),
                tags=served_strings(value.get("tags")),
                metadata=_mapping(value.get("metadata")),
                similarity=hit.similarity,
                memory_key=hit.memory_key,
                namespace=hit.namespace or input.namespace,
                graph=graph.model_dump() if graph is not None else None,
                template=is_template,
                run_stats=run_stats,
                status=status,
                quarantined=(
                    _own_fields(mark, _QUARANTINE_FIELDS) if isinstance(mark, dict) else None
                ),
                fail_prone_steps=fail_prone_steps,
                revision=served_revision(value),
                tool_overlap=round(overlap, 4),
                utility=utility,
                goal_similarity=goal_sim,
                score=round(axes + input.tool_boost * overlap + u_weight * utility, 6),
                for_agent=by_agent.get(input.agent, {}),
                actor=str(getattr(row, "actor", "") or ""),
                source_class=source_class,
                run_stats_by_agent=_match_agent_counts(by_agent, source_class, input.agent),
                rejected_revisions=rejected_revisions(value),
            )
        )
        guidance_rows.append(
            dict(row.model_dump(), content_sha256=row_content_sha256(row))
            if hasattr(row, "model_dump")
            else {}
        )
    guidance = await recall_guidance_for_rows(
        input.org, guidance_rows, procedure_statuses=[match.status for match in matches]
    )
    for match, use_guidance in zip(matches, guidance, strict=True):
        match.use_guidance = use_guidance
    # Fused score within a tier (situation×goal axes + tool overlap boost +
    # weighted ledger utility; equals similarity when no goal and no
    # recent_tools were given and the utility weight is 0); candidates
    # after everything else.
    ranked = sorted(
        zip(matches, matched, strict=True),
        key=lambda pair: (_STATUS_RANK.get(pair[0].status, 1), -pair[0].score),
    )
    _top = ranked[0][0] if ranked else None
    out = ProcedureMatchOutput(
        matches=[match for match, _ in ranked],
        matched=len(ranked),
        procedure_key=str(_top.memory_key) if _top else "",
        score=float(_top.score) if _top else 0.0,
    )
    out._hits = [hit for _, hit in ranked]
    return out


def _procedure_owner(m: _ProcedureMatch) -> str:
    """The subject who wrote a procedure: its actor without the `human:` / `process:` kind.
    A procedure with no recorded actor (one the worker mined) is owned by nobody: its
    user_id is a client-supplied label, not a subject."""
    return m.actor.removeprefix("human:").removeprefix("process:")


def own_procedures(matches: list[_ProcedureMatch], org: str) -> list[_ProcedureMatch]:
    """The matches the caller wrote in `org`. A pack injects procedures as steps to follow,
    so a teammate's procedure in a shared namespace is never auto-injected; procedure.match
    still finds it on request. Ownership is by principal: the caller's subject or, for a
    delegated token, its creator, each as the caller is in `org` (`subject_in`). Without an
    authenticated caller (auth off) all of them."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        return matches
    me = {s for s in (subject_in(auth, org), in_org(auth, org, auth.creator)) if s}
    return [m for m in matches if _procedure_owner(m) in me]


async def handle_procedure_list(input: ProcedureListInput) -> ProcedureListOutput:
    """Enumerate procedures — memory.list scoped by the procedure_ key prefix."""
    from server.memory.app.query import handle_memory_list

    list_in = MemoryListInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        prefix=_PROCEDURE_KEY_PREFIX + input.prefix,
        memory_type=PROCEDURAL_TYPE,
        limit=input.limit,
    )
    list_out = await handle_memory_list(list_in)
    # One read of the listed bodies. A list never reads a 'high' body: such a procedure is
    # listed by its key and the tags on its row.
    readable = [row.memory_key for row in list_out.entries if row.sensitivity != "high"]
    with own_write_reads():  # the body a procedure.add just revised, as memory.get read it
        bodies = await _procedure_rows(input, {input.namespace: readable})
    now = naive_utc_now()
    summaries: list[_ProcedureSummary] = []
    for row in list_out.entries:
        body = bodies.get((input.namespace, row.memory_key))
        expired = body is not None and body.expires_at is not None and body.expires_at <= now
        # The rows the summary's text is read from: the body's, with the listed row for
        # the tags a body does not hold, or the listed row alone when no body is read.
        # Under the wildcard agent the two can be different writers' rows of the key, so
        # the summary names the strictest class of the rows read.
        read = body if body is not None and not expired else None
        value: dict[str, Any] = read.value if read is not None else {}
        rows_read = [r for r in (read, None if "tags" in value else row) if r is not None]
        # The caller's tags, without the ones procedure.add and memory.set add themselves.
        row_tags = [
            t
            for t in row.tags
            if t != _PROCEDURE_TAG
            and not t.startswith((SENSITIVITY_TAG_PREFIX, ATTRIBUTE_TAG_PREFIX))
        ]
        summaries.append(
            _ProcedureSummary(
                name=str(value.get("name", row.memory_key.replace(_PROCEDURE_KEY_PREFIX, ""))),
                situation=str(value.get("situation", "")),
                tags=served_strings(value["tags"]) if "tags" in value else row_tags,
                memory_key=row.memory_key,
                created_at=row.created_at,
                source_class=strictest_of(*map(_row_class, rows_read)),
            )
        )
        if input.tags and not set(input.tags) & set(summaries[-1].tags):
            summaries.pop()  # caller-tag filter; drop if no overlap
    return ProcedureListOutput(procedures=summaries)


class _ProcedureRead(NamedTuple):
    """A procedure's row as `_load_procedure_value` read it."""

    value: dict[str, Any]
    # The optimistic-concurrency token for the write-back.
    content_sha256: str
    # The agent, user and session the row is held under, as the answer names them.
    stored: dict[str, str]
    # The class the row's text is read by (`_row_class`), for the answer that serves it and
    # the write over it (`_write_back_class`).
    source_class: str


async def _load_procedure_value(
    org: str, namespace: str, agent: str, user_id: str, session_id: str, memory_key: str
) -> _ProcedureRead:
    """The procedure row at `memory_key`. `memory.get` finds the same user's row under
    another agent or session, and the hash and the identity answered are of that row."""
    from server.memory.app.handlers import handle_memory_get

    get_input = MemoryGetInput(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
        fields=["value", "content_sha256"],  # none of the reads only a reader is served
    )
    # This read feeds a write-back under if_match_sha256. A lagging replica
    # can return the PREVIOUS version as a hit; folding against it would
    # re-apply runs the newer version already holds. Read the latest version,
    # always.
    get_input._strong_read = True
    get_out = await handle_memory_get(get_input)
    value = get_out.value if isinstance(get_out.value, dict) else None
    if not isinstance(value, dict) or "steps" not in value:
        # A read for a key that holds no procedure is 404
        # RESOURCE_NOT_FOUND on the wire, never an INTERNAL_ERROR 500.
        raise NotFoundError(f"no procedure at memory_key {memory_key!r}")
    stored = {
        "agent": get_out.agent,
        "user_id": get_out.user_id,
        "session_id": get_out.session_id,
    }
    return _ProcedureRead(value, get_out.content_sha256, stored, _row_class(get_out))


async def handle_procedure_record_run(
    input: ProcedureRecordRunInput,
) -> ProcedureRecordRunOutput:
    """Record one agent-reported execution. loom stores what the agent did —
    it never executes the graph.

    One INSERT into loom.procedure_runs against the procedure's current
    revision; the graph's counters catch up on the next procedure.evolve.
    The reply's run_stats = the row's folded stats + the ledger rows not yet
    folded, so callers see the run they just made.
    """
    from server.memory.app import procedure_ledger

    steps_taken = int(input.steps_taken) if input.steps_taken is not None else len(input.path)
    value = (
        await _load_procedure_value(
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
        )
    ).value
    revision = served_revision(value)
    folded_through = value.get("ledger_folded_through")
    if folded_through is not None and not _is_watermark(folded_through):
        # The count after the insert binds the watermark: a call that fails there has
        # recorded its run, and the same call sent again records it a second time.
        raise _unreadable(["ledger_folded_through"])
    await procedure_ledger.record(
        org=input.org,
        namespace=input.namespace,
        memory_key=input.memory_key,
        agent=input.agent,
        session_id=input.session_id,
        path=list(input.path),
        ok=input.ok,
        note=input.note,
        revision=revision,
        steps_taken=steps_taken,
        duration_ms=int(input.duration_ms),
        tokens=int(input.tokens),
    )
    since = folded_through or ""
    pending_total, pending_ok = await procedure_ledger.count_since(
        org=input.org,
        namespace=input.namespace,
        memory_key=input.memory_key,
        since=since,
    )
    folded = _run_counts(value.get("run_stats"))
    try:
        from server.observability.metrics import record_procedure_run

        record_procedure_run(ok=input.ok)
    except Exception:  # noqa: BLE001 — telemetry never fails the op
        pass
    return ProcedureRecordRunOutput(
        memory_key=input.memory_key,
        version=0,
        run_stats={
            "total": min(COUNT_MAX, folded["total"] + pending_total),
            "ok": min(COUNT_MAX, folded["ok"] + pending_ok),
            "unfolded": pending_total,
        },
    )


async def handle_procedure_locate(input: ProcedureLocateInput) -> ProcedureLocateOutput:
    """Serve the agent's local neighbourhood in a procedure graph: the node it
    is at (matched by id or tool name), the transitions `hops` steps ahead
    with their condition / guidance / pitfalls and outcome counts, and the
    proven path from here. Read-only; nothing is executed or synthesised."""
    read = await _load_procedure_value(
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_key,
    )
    value = read.value
    # A graph that cannot be read is located as an empty one: no node and no entry.
    graph = _walked_graph(value) or ProcedureGraph()
    at = input.at or (input.recent_path[-1] if input.recent_path else "")
    ctx = localize(graph, at, hops=input.hops, recent_path=list(input.recent_path))
    name = str(value.get("name", ""))

    notes: list[dict[str, Any]] = []
    if input.include_notes and input.max_notes and ctx.matched:
        ahead = {(t.src, t.dst) for layer in ctx.hops for t in layer}
        try:
            from server.memory.app import procedure_ledger

            for n in await procedure_ledger.failure_notes(
                org=input.org,
                namespace=input.namespace,
                memory_key=input.memory_key,
                limit=max(20, input.max_notes * 4),
            ):
                here = ctx.active.id if ctx.active else ""
                if (n["src"], n["dst"]) in ahead or n["dst"] == here:
                    notes.append(n)
                if len(notes) >= input.max_notes:
                    break
        except Exception as e:  # noqa: BLE001 — notes are evidence, not the answer
            degradations.partial("procedure.locate", "failure_notes_unread", e)
            log.debug("procedure.locate: failure notes unavailable: %s", e)

    rendered = render_local_context(ctx, name=name)
    if notes:
        rendered += "\nRecent failure notes on the transitions ahead:\n" + "\n".join(
            f"- [{n['src']}] -> [{n['dst']}]: {n['note']}" for n in notes
        )
    run_stats = _run_counts(value.get("run_stats"))
    return ProcedureLocateOutput(
        memory_key=input.memory_key,
        name=name,
        status=_status_of(value, run_stats),
        matched=ctx.matched,
        active=ctx.active.model_dump() if ctx.active is not None else None,
        hops=[[t.model_dump() for t in layer] for layer in ctx.hops],
        entry_nodes=list(ctx.entry_nodes),
        dominant_next=list(ctx.dominant_next),
        revisits=dict(ctx.revisits),
        looping=ctx.looping,
        exits=list(ctx.exits),
        failure_notes=notes,
        rendered=rendered,
        run_stats=run_stats,
        for_agent=_agent_counts(value).get(input.agent, {}),
        source_class=read.source_class,
    )
