"""`loom knowledge vector-search status|set|report`: a namespace's vector search method
per vector class and scope, over a running server's `knowledge.vector_search_status` and
`knowledge.vector_search_set` ops, as the token's principal, and the vector scopes past
their method's threshold over `knowledge.vector_search_report` (every org's over
`/v1/admin/vector_search.report`, a platform admin's read).

`status` prints one block per class that holds a scope, each scope on one line with its
sentence, warnings, clusters, figures, a line per ClickHouse replica of a graph a search
may read and what the threshold watch last found of it; then the other classes' defaults
and the org's use of the memory budget. `set` names a method, what a documents scope
reads while its graph cannot serve (`--fallback`), or both. It sends a dry run first and
prints what the change costs, the fallback's share of the searches and CPU among it; only
`--apply` sends the change, and only when the server took every field the dry run sent:
a server that ignores `vector_class` or `scope` would set the documents method in place
of the scope asked for, and one that ignores `fallback` would store the call without it,
so a dry run whose answer ignored any of them ends with the not-applied line and 1. Behind
one load balancer the apply can still reach such a server after another answered the dry
run, so an apply whose answer ignored either field says where the server applied the
method instead and exits 1. `status --class` read by a server that ignored the class
exits 1 the same way. With `--json` each command prints the op's answer, and `report
--all` the pages as one document with every page's notes.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import ROUND_HALF_UP, Context
from typing import Any, Final

from server.cli._client import (
    add_client_options,
    answered_detail,
    connect,
    detail_line,
    post_json,
    post_op,
    print_notes,
    refuse_unapplied,
    refused_for_agent,
    stored_without,
    unapplied,
)
from server.cli.knowledge_source import (
    UNSERVED_LINE,
    _call,
    _common,
    _phrase,
    _principal,
    no_route,
)
from server.core.numbers import percent
from server.core.vectors.index.classes import DERIVED_SCOPE, VECTOR_CLASSES
from server.knowledge.api.models_vector_search import VectorSearchReportInput
from server.knowledge.domain.vector_search_option import (
    MIRROR_SCOPE,
    NOTHING_TO_SET,
    REASON_DEFAULT_NOT_BUILT,
    REASON_DISABLED,
    binding_text,
    duration_text,
    no_recommendation,
    size,
    whole,
)

REPORT_OP: Final = "knowledge.vector_search_report"
# Every org's report: a platform admin's read, on a route of its own.
EVERY_ORG_ROUTE: Final = "/v1/admin/vector_search.report"
# The scopes a report page holds unless `--page-size` says otherwise: the op's default.
_PAGE_SIZE: Final[int] = VectorSearchReportInput.model_fields["page_size"].default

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
# A cost figure's three significant digits, a half rounded up as the dashboard's are.
_FIGURE: Final = Context(prec=3, rounding=ROUND_HALF_UP)
# A scope's phase in the dashboard's words, which the status line prints with a lower-case
# first letter; frontend/src/lib/vectorStatusProgress.fixture.json holds the same words.
PHASE_TEXT: Final = {
    "ready": "Ready",
    "queued": "Waiting for a build slot",
    "building": "Building",
    "verifying": "Verifying recall",
    "held": "Held",
    "failed": "Build failed",
    "backfilling": "Backfilling",
    "clustering": "Clustering",
    "warming": "Loading on replicas",
    "below_minimum": "Below the graph minimum",
}
# How the server counted the loaded bytes.
_COUNTED_BY: Final = {"observed": " (observed)", "block_capacity": " (block model)"}
_NO_VECTORS: Final = "This namespace holds no vectors yet."
# A server a release behind answers one flat documents status, with no `classes`.
_OLDER_SERVER: Final = (
    "The server answers the status of an older release, which this command does not "
    "read; upgrade the server, or pass --json to print its answer."
)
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
        "derived shadow (exact or codes_first, and ivf for documents and memory), mirror "
        "for the namespace's mirrored sources, which take no method",
    )
    p_set.add_argument("--apply", action="store_true", help="Set the method after the dry run")
    p_set.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_set.set_defaults(func=_cmd_set)
    report_help = (
        "List the vector scopes past their method's report share, or whose graph is not "
        f"helping their searches, ranked by their share of the scan CPU ({REPORT_OP})."
    )
    p_report = vsub.add_parser("report", help=report_help, description=report_help)
    who = p_report.add_mutually_exclusive_group()
    who.add_argument("--org", default="", help="Default: the token's org")
    who.add_argument(
        "--every-org", action="store_true", help="Every org's scopes; a platform admin's read"
    )
    _class_option(p_report, None, "Only this class's scopes")
    p_report.add_argument(
        "--page-size",
        type=int,
        default=_PAGE_SIZE,
        help=f"Scopes a page holds, 1 to 200 (default {_PAGE_SIZE})",
    )
    p_report.add_argument("--cursor", default=None, help="The next_cursor of the page before")
    p_report.add_argument("--all", action="store_true", help="Read every page")
    p_report.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    add_client_options(p_report)
    p_report.set_defaults(func=_cmd_report)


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


def follows_unbuilt(scope: dict[str, Any]) -> bool:
    """Whether a scope follows a class default that no build reads, as the server's
    reason says (`default_not_built`): its phase may say `queued`, yet nothing begins
    until the method is set for it. A default whose build is coming (a graph the
    discovery queued, or one that waits for its back-fill or budget room) is not, nor is
    a default while every index is switched off (`disabled`), a reason that says only
    that (`no_build_coming`). The dashboard's `followsUnbuilt` is tested against the same
    scopes."""
    return scope.get("source") == "default" and scope.get("reason") == REASON_DEFAULT_NOT_BUILT


def no_build_coming(scope: dict[str, Any]) -> bool:
    """Whether no build moves the scope on: it follows a default no build reads
    (`follows_unbuilt`), or every index is switched off (the reason `disabled`), which
    leaves a graph or clusters in the phase their rows hold, `queued`, `building` or
    `ready`. The dashboard's `noBuildComing` is tested against the same scopes."""
    return follows_unbuilt(scope) or scope.get("reason") == REASON_DISABLED


def scope_line(scope: dict[str, Any]) -> str:
    """`<scope>: configured <m>; serving <m>[, <n> clusters][; <phase>[ <p>%]][; fallback
    <f>]`, the clusters of an `ivf` that serves, as the dashboard's `servingText` counts
    them, and the fallback on a documents scope whose method is `hnsw`, set or the class
    default, the one method it applies to. A scope no build moves on (`no_build_coming`)
    names no phase: its sentence under the line says why it is scanned, as the
    dashboard's state does."""
    serving = scope["serving"]
    if serving == "ivf" and scope.get("clusters"):
        serving += f", {scope['clusters']:,} clusters"
    line = f"{scope_name(scope)}: configured {scope['configured']}; serving {serving}"
    if not no_build_coming(scope):
        word = PHASE_TEXT.get(scope["phase"], scope["phase"])
        line += f"; {word[:1].lower()}{word[1:]}"
        if scope.get("progress") is not None:
            line += f" {scope['progress']}%"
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
    share = f"your organization holds {percent(figures['share'])}% of its share"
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


def threshold_line(scope: dict[str, Any]) -> list[str]:
    """What the threshold watch last found of a scope: a line while it is past its report
    share, or its graph is not helping; none otherwise."""
    held = scope.get("threshold")
    if not held:
        return []
    state, not_helping = held["threshold_state"], "method_not_helping" in held.get("flags", [])
    if held.get("binding") is None or (state == "clear" and not not_helping):
        return []
    text = binding_text(
        held["binding"], held["share"], held["evaluated_method"], held.get("filtered_share")
    )
    recommended = held.get("recommended") or []
    if state == "clear":
        head = f"not helping: {text}"
    else:
        head = (
            f"threshold {state}{', not helping' if not_helping else ''}: {text}; projected "
            f"p95 {whole(held['projected_p95_ms']):,} ms, {whole(held['cpu_ms_per_search']):,} "
            "ms CPU per search"
        )
    if recommended:
        return [f"{head} (recommended {', '.join(recommended)})"]
    why = no_recommendation(
        scope.get("scope") or "", held.get("pending_build"), held.get("graph_refused")
    )
    return [f"{head}. {why}"]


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
        figures += replicas + threshold_line(scope)
        lines += ["    " + line for line in notes + figures]
    return lines


def budget_line(out: dict[str, Any]) -> list[str]:
    """The org's use of the budgets, for an admin's answer; none for a viewer's."""
    held = out.get("org_budget")
    if not held:
        return []
    memory = held.get("memory_share")
    line = "Organization budget use: " + (
        "index memory budget switched off" if memory is None else f"memory {percent(memory)}%"
    )
    if held.get("parts_share") is not None:
        line += f", parts {percent(held['parts_share'])}%"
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
    # A server that ignored the class did not answer for it.
    sent = list(body)
    if args.json:
        # With no `show`, `_call` prints the op's answer as JSON.
        return _call(args, _OP_STATUS, body, sent=sent)
    return _call(
        args,
        _OP_STATUS,
        body,
        show=lambda out: _print(status_lines(out, args.vector_class)),
        sent=sent,
    )


# --- The set ---


def figure(n: float) -> str:
    """A cost figure as the dashboard prints it: a whole number with separators from
    1,000 up, else three significant digits, never in exponent form. Both round the
    float's exact value half up, where a format spec rounds a half to even, and the
    branch is taken on the rounded figure, so 999.6 prints as 1,000."""
    rounded = _FIGURE.create_decimal_from_float(n)
    if rounded >= 1000:
        return f"{whole(n):,}"
    return format(rounded.normalize(), "f")


def fallback_cost_line(fallback: str, cost: dict[str, Any] | None) -> str:
    """`When the graph cannot serve, the exact scan: 12% of 0.5 searches a second, 0.25
    CPU seconds each, 0.015 CPU seconds a second (estimated).`, or with no `cost`, the
    searches of the last day not read, that it could not be read."""
    head = f"When the graph cannot serve, the {FALLBACK_WORDS.get(fallback, fallback)}:"
    if cost is None:
        return f"{head} {_COST_UNREAD}"
    return (
        f"{head} {percent(cost['share'])}% of {figure(cost['searches_per_second'])} searches a "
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
            f"Search p95: {whole(dry['p95_ms']):,} ms"
            + (f"; CPU per search: {whole(cpu):,} ms" if cpu is not None else "")
        )
    if dry.get("org_share") is not None:
        lines.append(f"Organization share of loaded memory: {percent(dry['org_share'])}%")
    if dry.get("deployment_share") is not None:
        lines.append(f"Deployment share of loaded memory: {percent(dry['deployment_share'])}%")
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
    sent = [k for k in body if k != "method"]
    if unapplied(dry, sent):
        if args.json:
            print(json.dumps(dry, indent=2, sort_keys=True))
        return refuse_unapplied(dry, sent) or 1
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


# --- The report ---


def _report_state(out: dict[str, Any]) -> list[str]:
    """The line above the report's rows, as the dashboard words it; none for a page with
    rows that is whole."""
    degraded = [str(d) for d in out.get("degraded") or []]

    def noted(effect: str) -> bool:
        return any(d.startswith(f"knowledge: {effect}") for d in degraded)

    lines = []
    if noted("watch_unread"):
        lines.append("Partial: the threshold watch could not be read.")
    elif out.get("last_pass_at") is None:
        lines.append("Not evaluated yet: the threshold watch has not completed a pass.")
    elif noted("watch_stale"):
        lines.append(
            f"Partial: the threshold watch last completed a pass at {out['last_pass_at']}."
        )
    if noted("restricted_unread"):
        lines.append("Partial: the namespaces your organization restricts could not be read.")
    if not lines and not out.get("entries"):
        lines.append(f"No scope is past {percent(out['report_share'])}% of its threshold.")
    return lines


# A report row's scope in the words a status line names it by (`scope_name`).
_SCOPE_WORDS = {
    "": "whole namespace",
    MIRROR_SCOPE: "mirrored sources",
    DERIVED_SCOPE: "derived shadow",
}


def _report_rows(rank: int | None, e: dict[str, Any]) -> list[str]:
    """Three lines of one scope, the first led by its rank when it is known."""
    where = f"{e['org']}/{e.get('label') or e['namespace']}"
    state = e["threshold_state"]
    if e["not_helping"]:
        state += ", not helping"
    text = binding_text(e["binding"], e["share"], e["serving"], e.get("filtered_share"))
    filtered = e.get("filtered_share")
    head = (
        f"{'' if rank is None else f'{rank:>2}  '}{e['vector_class']}  {where}  "
        f"{_SCOPE_WORDS.get(e['scope'], e['scope'])}  {e['configured']}→{e['serving']}  "
        f"{state}  {text}"
    )
    figures = (
        f"      scan CPU {percent(e['scan_cpu_share'])}%; projected p95 "
        f"{whole(e['projected_p95_ms']):,} ms, {whole(e['cpu_ms_per_search']):,} ms CPU per "
        f"search; filtered {'—' if filtered is None else f'{percent(filtered)}%'}"
    )
    recommended = e.get("recommended") or []
    if not recommended:
        why = no_recommendation(e["scope"], e.get("pending_build"), e.get("graph_refused"))
        return [head, figures, f"      {why}"]
    advice = f"      recommended {', '.join(recommended)}"
    if cost := e.get("cost"):
        minutes = max(1, whole(cost["build_seconds"] / 60))
        advice += (
            f" ({recommended[0]}: {size(cost['memory_bytes'])} loaded, about {minutes:,} min "
            "to build)"
        )
    return [head, figures, advice]


def _show_report(
    out: dict[str, Any], args: argparse.Namespace, org: str | None, next_cursor: str | None
) -> None:
    """The report as text. A page read from `--cursor` prints no rank, which counts from
    the first page; a page with more after it ends with the command that reads the next,
    whose cursor is bound to the org and the class, at the page size of this one."""
    lines = _report_state(out)
    for rank, e in enumerate(out.get("entries") or [], start=1):
        lines += _report_rows(None if args.cursor else rank, e)
    if next_cursor:
        who = "--every-org" if org is None else f"--org {org}"
        cls = f" --class {args.vector_class}" if args.vector_class else ""
        page = f" --page-size {args.page_size}" if args.page_size != _PAGE_SIZE else ""
        lines.append(
            f"More scopes: rerun with {who}{cls}{page} --cursor {next_cursor}, or --all for "
            "every page."
        )
    print("\n".join(lines))


def _report_page(
    args: argparse.Namespace, token: str, body: dict[str, Any]
) -> dict[str, Any] | None:
    """One page of the report, or None once the refusal is printed: one org's from the op,
    every org's from `EVERY_ORG_ROUTE`."""
    if body["org"] is None:
        asked = EVERY_ORG_ROUTE
        # `connect` leaves the server with no trailing slash.
        status, out = post_json(f"{args.server_url}{EVERY_ORG_ROUTE}", body, token)
    else:
        asked = REPORT_OP
        status, out = post_op(args.server_url, REPORT_OP, body, token)
    if status == 0:
        print(f"{asked} → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return None
    if status != 200:
        line = detail_line(status, _phrase(status), answered_detail(out))
        print(f"{asked} → {line}", file=sys.stderr)
        if no_route(status, out.get("detail")):
            print(UNSERVED_LINE.format(op=asked), file=sys.stderr)
        return None
    return out


def _merged(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """The pages `--all` read as one document: their entries in order, the last page's
    pass and share, and every page's `degraded` and `ignored_args` entries, sorted and
    once each. As in one page's answer, each key is there only when a page holds an
    entry, so a script tests for it. The op's input refuses an unknown key, so a page's
    `ignored_args` names only a request header the server did not honour, with no guess
    in `did_you_mean`."""
    last = pages[-1]
    merged: dict[str, Any] = {
        "entries": [e for page in pages for e in page.get("entries") or []],
        "last_pass_at": last.get("last_pass_at"),
        "report_share": last.get("report_share"),
    }
    for key in ("degraded", "ignored_args"):
        if held := sorted({str(n) for page in pages for n in page.get(key) or []}):
            merged[key] = held
    return merged


def _cmd_report(args: argparse.Namespace) -> int:
    # Its own call: `_call` sends a namespace, which the op refuses, and makes one call.
    org: str | None = None
    if args.every_org:
        token, source = connect(args)
        if refused_for_agent(source):
            return 2
    else:
        principal = _principal(args)
        if principal is None:
            return 2
        token, org = principal
    body: dict[str, Any] = {"org": org, "page_size": args.page_size}
    if args.vector_class:
        body["vector_class"] = args.vector_class
    cursor, pages = args.cursor, []
    while True:
        out = _report_page(args, token, body | ({"cursor": cursor} if cursor else {}))
        if out is None:
            return 1
        pages.append(out)
        cursor = out.get("next_cursor")
        if not (args.all and cursor):
            break
    merged = _merged(pages)
    if args.json:
        print(json.dumps(merged if args.all else pages[-1], indent=2, sort_keys=True))
    else:
        _show_report(merged, args, org, cursor)
        # The state line words the report's own partial reads; the notes name every
        # part a page could not read, those included.
        print_notes(*pages)
    return 0
