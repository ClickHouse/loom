"""`loom instance export` and `loom instance import`: move orgs from one deployment into
another (`docs/operations/consolidation.md`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from server.cli._apply import add_apply_flags


def register_instance_cli(sub: Any) -> None:
    p = sub.add_parser(
        "instance",
        help="Move orgs between deployments: export a bundle on the source, import it on the "
        "target by a reviewed plan.",
    )
    isub = p.add_subparsers(dest="subcommand", required=True)  # tags cli.instance.<cmd>
    e = isub.add_parser(
        "export",
        help="Write the selected orgs' namespaces, accounts, grants, memories and documents "
        "into a new bundle directory. Reads only.",
    )
    e.add_argument(
        "--org", dest="orgs", action="append", required=True, help="An org to export (repeat)"
    )
    e.add_argument(
        "--namespace",
        dest="namespaces",
        action="append",
        default=None,
        help="Export only this namespace, with the accounts that own it or hold grants on it "
        "(repeat; default: every memory namespace of the orgs)",
    )
    e.add_argument("--out", required=True, type=Path, help="A new or empty directory")
    e.set_defaults(func=_cmd_export)
    i = isub.add_parser(
        "import",
        help="Plan a bundle's import against this deployment and print it; with --apply and "
        "the plan's digest, write it.",
    )
    i.add_argument("--bundle", required=True, type=Path, help="The bundle directory")
    i.add_argument(
        "--map", type=Path, default=None, help="The YAML map of orgs, namespaces and subjects"
    )
    i.add_argument(
        "--expect-plan",
        default="",
        help="The digest the dry run printed: --apply refuses a plan that changed since",
    )
    add_apply_flags(i, writes="write the plan")
    i.set_defaults(func=_cmd_import, apply_gated=False)  # its own hint names the digest


def _cmd_export(args: argparse.Namespace) -> int:
    from server.cli._ch import reads, run_connected
    from server.cli._proc import TERMINATED_EXIT, Terminated, cancel_on_sigterm
    from server.cli.instance_bundle import BundleError
    from server.cli.instance_export import export

    async def _run(ch: Any) -> dict[str, Any]:
        # SIGTERM unwinds the export too, so its writer removes what it wrote.
        return await cancel_on_sigterm(
            export(ch, orgs=args.orgs, namespaces=args.namespaces, out=args.out)
        )

    try:
        m = run_connected(_run, org_free=reads("exports the selected orgs' rows"))
    except BundleError as e:
        raise SystemExit(str(e)) from None
    except Terminated:
        raise SystemExit(TERMINATED_EXIT) from None
    for org, names in m["namespaces"].items():
        print(f"{org}: {len(names)} namespace(s)")
    for name, s in m["sections"].items():
        print(f"  {name}: {s['rows']} row(s)")
    print(f"  originals: {m['originals']}")
    print(f"wrote {args.out}")
    return 0


def _print_plan(bundle: Any, p: Any, targets: Any) -> None:
    from server.cli.instance_import import carried, source_key
    from server.cli.instance_plan import proposal_yaml, takes_approval
    from server.memory.app.provenance import writer_actor

    importer = writer_actor()  # the owner the import writes (`_Run.actor`)
    content = carried(bundle)
    owners = {
        (r["org"], r["namespace"]): r.get("owner_email") for r in bundle.records("namespaces")
    }
    subjects = p.subject_map()
    for d in p.namespaces:
        land = "skip" if d.action == "skip" else f"{d.action} {d.target_org}/{d.target}"
        account = f" (account, {d.account})" if d.account else ""
        done = (d.target, source_key(bundle, d.source_org, d.source)) in targets[d.target_org].done
        # A row an earlier run wrote (the plan refused any other) keeps an owner it landed,
        # and takes approval only where it is still open.
        landed = targets[d.target_org].namespaces.get(d.target) if d.action == "create" else None
        joins = ""
        if not done and takes_approval(d, landed):
            joins = " (lands with self-join by approval: the target org serves others)"
        note = ""
        if done:
            note = " (an earlier run finished it: skipped)"
        elif d.action != "skip" and (d.source_org, d.source) not in content:
            note = " (its row only: a bundle that selects it brings its content)"
        owner = owners.get((d.source_org, d.source))
        kept = landed is not None and landed.get("owner_email") != importer
        if d.action == "create" and not (
            d.account or done or kept or subjects.get((d.source_org, owner))
        ):
            note += " (owned by the import: no owner lands)"
        print(f"  namespace {d.source_org}/{d.source} → {land}{account}{joins}{note}")
    for s in p.subjects:
        to = f" → {s.target}" if s.action in ("map", "claim") else ""
        note = f"  [{s.note}]" if s.note else ""
        print(f"  subject {s.source_org}/{s.subject}: {s.action}{to}{note}")
    if n := bundle.rows("blacklist"):
        print(
            f"  refusals: {n} source pattern(s), each on the created namespaces above that it "
            "reaches; a merge refuses the rows it brings by them"
        )
    if n := bundle.rows("memory_refusals"):
        print(
            f"  deletion refusals: {n} source row(s), each with the namespace it reaches once "
            "its content lands; a merge stores only a named user's, and the receipt counts the "
            "rest as deletion_refusals_left_out"
        )
    for section in ("service_accounts", "bots", "connected_accounts"):
        if n := bundle.rows(section):
            print(f"  {section}: {n} to set up again on the target (listed by --apply)")
    left = bundle.manifest["left_behind"]
    counted: dict[str, int] = {}
    for r in left["rows"]:
        counted[r["kind"]] = counted.get(r["kind"], 0) + int(r["n"])
    for kind in ("code_repos", "knowledge_sources"):
        if n := len(left[kind]):
            print(f"  left behind: {kind}: {n} to register again")
    for kind, n in sorted(counted.items()):
        print(f"  left behind: {kind}: {n} row(s)")
    if p.problems:
        print(f"{len(p.problems)} problem(s): the plan is refused")
        for problem in p.problems:
            print(f"  ✗ {problem}")
        if p.proposals:
            print("map entries that settle them (edit, add to --map, plan again):")
            print(proposal_yaml(p))
        return
    print(f"plan {p.digest}")


def _resolver_numpy_installed() -> bool:
    """With the conflict resolver on, numpy must be installed: a merge writes through
    `memory.bulk_set` in this process, whose fail-open mark step would land the rows
    unmarked without it. Prints why and answers False when it is not."""
    from server.memory.app.conflict_resolver import require_numpy

    try:
        require_numpy()
    except RuntimeError as e:
        print(f"loom: {e}", file=sys.stderr)
        return False
    return True


def _cmd_import(args: argparse.Namespace) -> int:
    import yaml

    from server.cli._ch import check_acceptance, run_connected
    from server.cli.instance_bundle import Bundle, BundleError
    from server.cli.instance_import import apply, build_plan, check, load_target
    from server.cli.instance_plan import MapError, parse_map
    from server.core.ch import sequential_reads
    from server.memory.app.blacklist_guard import whole_checks

    try:
        bundle = Bundle.open(args.bundle)
        rules = parse_map(yaml.safe_load(args.map.read_text()) if args.map else None)
    except (BundleError, MapError, OSError, yaml.YAMLError) as e:
        raise SystemExit(str(e)) from None
    # The orgs the plan reads: the manifest's namespaces name them.
    target_orgs = sorted({rules.orgs.get(o, o) for o in bundle.manifest["namespaces"]})

    async def _run(ch: Any) -> int:
        # Every read sees the target's latest writes, on whichever replica it lands: what a
        # rerun must not write again is decided by them. No request waits on the run, so
        # the blacklist checks each value whole rather than within a request's budget.
        with sequential_reads(), whole_checks():
            return await _plan_and_apply(ch)

    async def _plan_and_apply(ch: Any) -> int:
        targets, signs_in = await load_target(ch, target_orgs)
        p = build_plan(bundle, rules, targets, signs_in)
        await check(ch, bundle, p, targets)
        _print_plan(bundle, p, targets)
        if p.problems:
            return 1
        if args.dry_run:
            print(
                "dry run: nothing was written; re-run with --apply --expect-plan "
                f"{p.digest} to write",
                file=sys.stderr,
            )
            return 0
        if args.expect_plan != p.digest:
            print(
                f"--expect-plan {args.expect_plan!r} is not this plan ({p.digest}): review it",
                file=sys.stderr,
            )
            return 2
        # Only a merge writes through `memory.bulk_set`. Checked before the target orgs
        # are declared, so a refused run records nothing.
        if any(d.action == "merge" for d in p.namespaces) and not _resolver_numpy_installed():
            return 2
        # The target orgs are declared, and a recording cell records them, only to write a
        # reviewed plan.
        await check_acceptance(orgs=target_orgs)
        try:
            receipt = await apply(ch, bundle, p, targets)
        except BundleError as e:  # a file changed since the dry run read it
            raise SystemExit(f"{e}: the import stopped part way; run it again") from None
        print(json.dumps(receipt, indent=2, default=str))
        return 0

    return run_connected(_run, orgs=())
