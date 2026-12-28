"""`loom knowledge vector-search status|set`: a namespace's vector search method per
vector class and scope, over a running server's `knowledge.vector_search_status` and
`knowledge.vector_search_set` ops, as the token's principal.

`status` prints one block per class that holds a scope, each scope on one line with its
sentence, warnings, clusters, figures and a line per ClickHouse replica of a graph a
search may read, then the other classes' defaults and the org's use of the memory
budget. `set` names a method, what a documents scope reads while its graph cannot serve
(`--fallback`), or both. It sends a dry run first and prints what the change costs, the
fallback's share of the searches and CPU among it; only `--apply` sends the change, and
only when the server took every field the dry run sent: a server that ignores
`vector_class` or `scope` would set the documents method in place of the scope asked
for, and one that ignores `fallback` would store the call without it. Behind one
load balancer the apply can still reach such a server after another answered the dry
run, so an apply whose answer ignored either field says where the server applied the
method instead and exits 1. With `--json` either command prints the op's answer.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from typing import Any, Final

from server.cli._client import print_notes, refuse_unapplied, stored_without, unapplied
from server.cli.knowledge_source import _call, _common
from server.core.vectors.index.classes import DERIVED_SCOPE, VECTOR_CLASSES
from server.knowledge.domain.vector_search_option import (
    MIRROR_SCOPE,
    NOTHING_TO_SET,
    REASON_DEFAULT_NOT_BUILT,
    duration_text,
    size,
)

_OP_STATUS: Final = "knowledge.vector_search_status"
_OP_SET: Final = "knowledge.vector_search_set"
_METHODS: Final = ("exact", "codes_first", "hnsw", "ivf", "brute_force", "default")
_FALLBACKS: Final = ("copy", "exact")
# What each fallback reads, as the cost line, the status and the dashboard name it.
FALLBACK_WORDS: Final = {"copy": "coded copy", "exact": "exact scan"}
# A set with neither a method nor a fallback: the server's sentence, with the flag's name.
_NOTHING: Final = NOTHING_TO_SET.replace("a fallback", "--fallback")
# A dry run's fallback cost when the server could not read the last day's searches.
_COST_UNREAD: Final = "its cost could not be read."
# A scope's phase as the status line prints it.
PHASE_TEXT: Final = {
    "ready": "ready",
    "queued": "queued",
    "building": "building",
    "verifying": "verifying",
    "held": "held",
    "failed": "failed",
    "backfilling": "backfilling",
    "clustering": "clustering",
    "warming": "warming",
    "below_minimum": "below minimum",
}
# How the server counted the loaded bytes.
_COUNTED_BY: Final = {"observed": " (observed)", "block_capacity": " (block model)"}
_NO_VECTORS: Final = "This namespace holds no vectors yet."
# A server a release behind answers one flat documents status, with no `classes`.
_OLDER_SERVER: Final = (
    "The server answers the status of an older release, which this command does not "
    "read; upgrade the server, or pass --json to print its answer."
)
_STOPPED: Final = "The server does not take {keys} yet; nothing was changed."
# What a server that ignored the apply's class or scope set in its place.
_SET_ELSEWHERE: Final = "the server applied the method to the {cls} class's whole namespace instead"
_HINT: Final = "Pass --apply to set it."


def register_knowledge_vector_search_cli(ksub: Any) -> None:
    p = ksub.add_parser(
        "vector-search",
        help="A namespace's vector search method per class and scope, over a running server.",
    )
    vsub = p.add_subparsers(dest="vector_search_command", required=True)
    status_help = (
        "Print each vector class's default and, for every class the namespace holds, "
        f"each scope's method, phase and figures ({_OP_STATUS})."
    )
    p_status = vsub.add_parser("status", help=status_help, description=status_help)
    _common(p_status, "The namespace whose methods are read")
    _class_option(p_status, None, "Print this class alone, whatever the namespace holds")
    p_status.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_status.set_defaults(func=_cmd_status)
    set_help = (
        "Set the method of one class and scope, what a documents scope reads while its "
        "graph cannot serve (--fallback), or both. It prints a dry run first, what the "
        f"change costs; only --apply changes it ({_OP_SET})."
    )
    p_set = vsub.add_parser("set", help=set_help, description=set_help)
    _common(p_set, "The namespace whose method is set")
    p_set.add_argument(
        "method",
        nargs="?",
        choices=_METHODS,
        help="exact: a full-precision scan. codes_first: a scan of compressed codes, "
        "rescored. hnsw: a graph index; approximate, loaded in memory. ivf: clustered "
        "codes. brute_force: the scope's scan. default: clear the override, so the scope "
        "follows its default, the class default or, for derived, the shadow's scan. Left "
        "out, the method stays as it is",
    )
    p_set.add_argument(
        "--fallback",
        choices=_FALLBACKS,
        help="What a documents scope whose method is hnsw, set or the class default, "
        "reads while its graph cannot serve a search: copy, its coded copy (through its "
        "clusters once they are verified), or exact, a full-precision scan",
    )
    _class_option(p_set, "documents", "The vector class (default: documents)")
    p_set.add_argument(
        "--scope",
        default="",
        help="The scope: '' for the whole namespace (default), private or shared for "
        "memory, agent:<agent> for one agent's conversations, derived for the namespace's "
        "derived shadow (exact or codes_first for documents and conversations; memory's "
        "follows the memory scan), mirror for the namespace's mirrored sources, which "
        "take no method",
    )
    p_set.add_argument("--apply", action="store_true", help="Set the method after the dry run")
    p_set.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_set.set_defaults(func=_cmd_set)


def _class_option(p: argparse.ArgumentParser, default: str | None, text: str) -> None:
    p.add_argument(
        "--class", dest="vector_class", choices=VECTOR_CLASSES, default=default, help=text
    )


# --- The status ---


def scope_name(scope: dict[str, Any]) -> str:
    """A scope as the lines name it: `whole namespace`, `mirrored sources`, `derived
    shadow`, its label, or its id."""
    if scope.get("scope") == MIRROR_SCOPE:
        return "mirrored sources"
    if scope.get("scope") == DERIVED_SCOPE:
        return "derived shadow"
    return scope.get("label") or scope.get("scope") or "whole namespace"


def scope_line(scope: dict[str, Any]) -> str:
    """`<scope>: configured <m>; serving <m>[, <n> clusters][; <phase>[ <p>%]][; fallback
    <f>]`, the fallback on a documents scope whose method is `hnsw`, set or the class
    default, the one method it applies to. A scope that follows the class default gets
    no build until its method is set for it, so its line names no phase: the server's
    sentence below it says why."""
    serving = scope["serving"]
    if scope.get("clusters"):
        serving += f", {scope['clusters']:,} clusters"
    line = f"{scope_name(scope)}: configured {scope['configured']}; serving {serving}"
    if scope.get("reason") == REASON_DEFAULT_NOT_BUILT:
        return line
    phase = PHASE_TEXT.get(scope["phase"], scope["phase"])
    if scope.get("progress") is not None:
        phase += f" {scope['progress']}%"
    line = f"{line}; {phase}"
    if scope.get("fallback") and scope["configured"] == "hnsw":
        line += f"; fallback {scope['fallback']}"
    return line


def _figures(scope: dict[str, Any]) -> list[str]:
    """The scope's sizes, each one the answer holds. A viewer's answer holds them on
    the documents class's whole-namespace scope alone."""
    parts = []
    if scope.get("rows") is not None:
        parts.append(f"{scope['rows']:,} rows")
    if scope.get("indexed_rows") is not None:
        parts.append(f"{scope['indexed_rows']:,} indexed")
    if scope.get("memory_bytes") is not None:
        counted = _COUNTED_BY.get(scope.get("memory_counted_by") or "", "")
        parts.append(f"loaded {size(scope['memory_bytes'])}{counted}")
    if scope.get("parts") is not None:
        parts.append(f"{scope['parts']:,} parts")
    return ["; ".join(parts)] if parts else []


def ivf_line(scope: dict[str, Any]) -> list[str]:
    """The clusters of a scope with an `ivf` block, as the dashboard prints them:
    `ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 (strict
    0.975), fresh tier 1,200 rows, upkeep due`. Each part the answer holds: a viewer's
    holds no generation, fresh tier or upkeep."""
    block = scope.get("ivf")
    if not block:
        return []
    generation = scope.get("generation")
    if generation == 0:
        parts = ["read as one cluster"]
    else:
        parts = [f"generation {generation:,}"] if generation else []
        if scope.get("clusters"):
            parts.append(f"{scope['clusters']:,} clusters")
        if block.get("clusters_capped_by") and parts:
            parts[-1] += f" (capped by {block['clusters_capped_by']})"
    parts += [f"probes {block['probes']:,}", f"multiplier {block['codes_multiplier']:,}"]
    if scope.get("recall") is not None:
        recall = f"recall {scope['recall']:.3f}"
        if block.get("checked_recall_strict") is not None:
            recall += f" (strict {block['checked_recall_strict']:.3f})"
        parts.append(recall)
    if scope.get("fresh_rows") is not None:
        parts.append(f"fresh tier {scope['fresh_rows']:,} rows")
    if scope.get("recentre_due"):
        parts.append("upkeep due")
    return ["ivf: " + ", ".join(parts)]


def _table_line(scope: dict[str, Any]) -> str:
    """The index table the scope's index is in, with its active parts against the part
    budget and the org's share of them where the server reports them (to a platform
    admin); '' when it names no table, as a server one release behind does not."""
    table, figures = scope.get("table"), scope.get("part_budget")
    if not figures:
        return f"Index table: {table}." if table else ""
    held = f"{figures['parts']:,} of {figures['budget']:,} parts"
    share = f"your organization holds {figures['share']:.0%} of its share"
    if table:
        return f"Index table: {table} ({held}; {share})."
    return f"Index table: not placed yet; {figures['table']} holds {held}; {share}."


def _replica_line(replica: dict[str, Any]) -> str:
    """One replica of a graph's scope: the graph serves searches only once every replica
    holds it."""
    if not replica["warm"]:
        return f"Replica {replica['replica']}: cold, searches read the scan."
    took = replica.get("warmup_seconds")
    loaded = f", loaded in {took:,.1f} s after a restart" if took is not None else ""
    return f"Replica {replica['replica']}: warm since {replica['warmed_at']}{loaded}."


def copy_line(block: dict[str, Any]) -> str:
    """The line of a class's coded copy, with the status's own progress figure:
    `Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since <time>`, or its
    state alone in any other state: `Vector copy: ready`."""
    if block["state"] != "backfilling":
        return f"Vector copy: {block['state']}"
    since = f" since {block['started_at']}" if block.get("started_at") else ""
    again = " (copy rows were missing)" if block.get("reason") == "copy_rows_missing" else ""
    return (
        f"Vector copy: backfilling {block['progress']}% ({block['copied']:,} of "
        f"{block['total']:,} rows){since}{again}"
    )


def _class_block(block: dict[str, Any]) -> list[str]:
    """A class's header, its copy line and each scope's lines."""
    head = f"{block['vector_class']} (default {block['default']}"
    if block.get("exact_tables"):
        head += f", exact: {', '.join(block['exact_tables'])}"
    lines = [head + ")"]
    if block.get("vector_copy"):
        lines.append("  " + copy_line(block["vector_copy"]))
    for scope in block["scopes"]:
        lines.append("  " + scope_line(scope))
        notes = [scope["detail"]] if scope.get("detail") else []
        notes += [w["text"] for w in scope.get("warnings") or []]
        table = _table_line(scope)
        replicas = [_replica_line(r) for r in scope.get("replicas") or []]
        figures = ivf_line(scope) + _figures(scope) + ([table] if table else [])
        lines += ["    " + line for line in notes + figures + replicas]
    return lines


def budget_line(out: dict[str, Any]) -> list[str]:
    """The org's use of the budgets, for an admin's answer; none for a viewer's."""
    held = out.get("org_budget")
    if not held:
        return []
    if held.get("memory_share") is None:
        return ["Organization budget use: index memory budget switched off"]
    line = f"Organization budget use: memory {held['memory_share']:.0%}"
    if held.get("parts_share") is not None:
        line += f", parts {held['parts_share']:.0%}"
    return [line]


def status_lines(out: dict[str, Any], only: str | None = None) -> list[str]:
    """The status per class and scope; with `only`, that class's block alone."""
    if "classes" not in out:
        return [_OLDER_SERVER]
    blocks = [c for c in out["classes"] if only in (None, c["vector_class"])]
    lines = [line for c in blocks if c["scopes"] or only for line in _class_block(c)]
    if only is None:
        if not lines:
            lines.append(_NO_VECTORS)
        others = [f"{c['vector_class']} {c['default']}" for c in blocks if not c["scopes"]]
        if others:
            lines.append(f"Other class defaults: {', '.join(others)}.")
    return lines + budget_line(out)


def _cmd_status(args: argparse.Namespace) -> int:
    body = {"vector_class": args.vector_class} if args.vector_class else {}
    if args.json:
        # With no `show`, `_call` prints the op's answer as JSON.
        return _call(args, _OP_STATUS, body)
    return _call(
        args, _OP_STATUS, body, show=lambda out: _print(status_lines(out, args.vector_class))
    )


# --- The set ---


def figure(n: float) -> str:
    """A cost figure as the dashboard prints it: a whole number with separators from
    1,000 up, else three significant digits, never in exponent form. The branch is taken
    on the rounded figure, so 999.6 prints as 1,000."""
    rounded = Decimal(f"{n:.3g}")
    if rounded >= 1000:
        return f"{n:,.0f}"
    return format(rounded, "f")


def fallback_cost_line(fallback: str, cost: dict[str, Any] | None) -> str:
    """`When the graph cannot serve, the exact scan: 12% of 0.5 searches a second, 0.25
    CPU seconds each, 0.015 CPU seconds a second (estimated).`, or with no `cost`, the
    searches of the last day not read, that it could not be read."""
    head = f"When the graph cannot serve, the {FALLBACK_WORDS.get(fallback, fallback)}:"
    if cost is None:
        return f"{head} {_COST_UNREAD}"
    return (
        f"{head} {cost['share']:.0%} of {figure(cost['searches_per_second'])} searches a "
        f"second, {figure(cost['cpu_seconds_per_search'])} CPU seconds each, "
        f"{figure(cost['cpu_seconds_per_second'])} CPU seconds a second ({cost['source']})."
    )


def dry_run_lines(dry: dict[str, Any], fallback: str | None = None) -> list[str]:
    """What the change costs, one figure a line, the `fallback` the call names among
    them, then each warning with its setting."""
    lines = []
    if dry["parts"]:
        lines.append(
            f"Partitions: {dry['partitions']:,}; parts: {dry['parts']:,}; the index table "
            f"will hold {dry['table_parts']:,} of {dry['part_budget']:,}"
        )
    lines.append(
        f"Loaded memory: {size(dry['memory_bytes'])}; storage: {size(dry['storage_bytes'])}"
    )
    lines.append(
        f"Build: {duration_text(dry['build_seconds'])}; rebuild: "
        f"{duration_text(dry['rebuild_seconds'])}; cold load: "
        f"{duration_text(dry['cold_load_seconds'])}"
    )
    if dry.get("dead_row_rebuild_seconds") is not None:
        lines.append(
            f"Rebuilt for dead rows about every {duration_text(dry['dead_row_rebuild_seconds'])}"
        )
    if dry.get("p95_ms") is not None:
        cpu = dry.get("cpu_ms_per_search")
        lines.append(
            f"Search p95: {dry['p95_ms']:,.0f} ms"
            + (f"; CPU per search: {cpu:,.0f} ms" if cpu is not None else "")
        )
    if dry.get("org_share") is not None:
        lines.append(f"Organization share of loaded memory: {dry['org_share']:.0%}")
    if dry.get("deployment_share") is not None:
        lines.append(f"Deployment share of loaded memory: {dry['deployment_share']:.0%}")
    if dry.get("clusters") is not None:
        lines.append(f"Clusters: {dry['clusters']:,}")
    if fallback:
        lines.append(fallback_cost_line(fallback, dry.get("fallback_cost")))
    for w in dry.get("warnings") or []:
        lines.append(f"Warning: {w['text']}" + (f" ({w['setting']})" if w.get("setting") else ""))
    return lines


def _scope_of(out: dict[str, Any], cls: str, scope: str) -> dict[str, Any] | None:
    """The scope the call set, in the answer's status; None from a server that does not
    answer it."""
    for block in out.get("classes") or []:
        if block["vector_class"] == cls:
            return next((s for s in block["scopes"] if s["scope"] == scope), None)
    return None


def _scope_label(cls: str, scope: str) -> str:
    return f"{cls} {scope_name({'scope': scope})}"


def _print(lines: list[str]) -> None:
    print("\n".join(lines))


def _cmd_set(args: argparse.Namespace) -> int:
    if args.method is None and args.fallback is None:
        print(_NOTHING, file=sys.stderr)
        return 2
    # The class and the scope only away from their defaults: a plain documents call
    # reads the same to every server, and only one away from them can be ignored. The
    # method and the fallback only when given.
    body: dict[str, Any] = {}
    if args.method is not None:
        body["method"] = args.method
    if args.fallback is not None:
        body["fallback"] = args.fallback
    if args.vector_class != "documents":
        body["vector_class"] = args.vector_class
    if args.scope:
        body["scope"] = args.scope
    answers: list[dict[str, Any]] = []
    rc = _call(args, _OP_SET, {**body, "dry_run": True}, show=answers.append, whole=True)
    if rc:
        return rc
    dry = answers[0]
    ignored = sorted(set(dry.get("ignored_args") or ()) & (set(body) - {"method"}))
    if ignored:
        if args.json:
            print(json.dumps(dry, indent=2, sort_keys=True))
        print(_STOPPED.format(keys=", ".join(ignored)), file=sys.stderr)
        return 2
    if not args.apply:
        if args.json:
            print(json.dumps(dry, indent=2, sort_keys=True))
            return 0
        _print(_dry_run_text(args, body, dry) + [_HINT])
        print_notes(dry)
        return 0
    rc = _call(args, _OP_SET, {**body, "dry_run": False}, show=answers.append, whole=True)
    if rc:
        return rc
    applied = answers[1]
    # Another server than the dry run's can take the apply: one a release behind sets
    # the method without the class or the scope it ignored, which is no success.
    sent = [k for k in body if k != "method"]
    missed = unapplied(applied, sent)
    if args.json:
        print(json.dumps(applied, indent=2, sort_keys=True))
    elif missed:
        _print(_dry_run_text(args, body, dry))
    else:
        scope = _scope_of(applied, args.vector_class, args.scope)
        verb = "Applied" if applied.get("changed") else "Unchanged"
        shown = scope_line(scope) if scope else _scope_label(args.vector_class, args.scope)
        _print([*_dry_run_text(args, body, dry), "", f"{verb}: {shown}"])
        print_notes(applied)
    cls = "documents" if "vector_class" in missed else args.vector_class
    # A server that ignores only the fallback stored the rest of the call; a retry
    # changes nothing.
    then = _SET_ELSEWHERE.format(cls=cls) if {"vector_class", "scope"} & set(missed) else None
    return refuse_unapplied(applied, sent, then=then or stored_without(missed)) or 0


def _dry_run_text(args: argparse.Namespace, body: dict[str, Any], dry: dict[str, Any]) -> list[str]:
    """The dry run's header, `Dry run: nothing changed. <class> <scope>: <method>[,
    fallback <f>].`, naming what the call sends, then its lines: of a set of the
    fallback alone, which builds nothing, its cost line alone. `default` names the
    method it resolves to."""
    cost = dry.get("dry_run")
    sent = []
    if method := body.get("method"):
        sent.append(f"default ({cost['method']})" if method == "default" and cost else method)
    fallback = body.get("fallback")
    if fallback:
        sent.append(f"fallback {fallback}")
    what = ", ".join(sent)
    head = f"Dry run: nothing changed. {_scope_label(args.vector_class, args.scope)}: {what}."
    if not cost:
        return [head]
    if fallback and not method:
        return [head, fallback_cost_line(fallback, cost.get("fallback_cost"))]
    return [head, *dry_run_lines(cost, fallback)]
