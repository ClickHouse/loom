"""`loom org`, run with the deployment's own credentials: on the org's cell with the cell's
configuration, or with no router the deployment's (docs/architecture/cells.md).

`loom org admin add --org <org> --subject <subject>` makes an account of the org its org
admin. With no router under the ClickHouse authority, `--claim` instead reissues the org's
owner claim and prints it, so a first admin needs no account yet. Both need no platform
admin and are audited in the org with actor `operator:<os user>`.

`loom org erase --org <org>`: run a deleted org's deletion again (docs/architecture/
cells.md, "Deleting an org"). A request admitted before the org's stop that committed after
its count can leave rows behind; the org_delete job's next pass erases and counts them
again. Refused for an org that is neither deleting nor deleted."""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Any

from server.cli._ch import run_connected, writes


def register_org_cli(sub: Any) -> None:
    p = sub.add_parser(
        "org", help="An org's first admin and its deletion, on this cell or deployment."
    )
    osub = p.add_subparsers(dest="org_command", required=True)
    p_admin = osub.add_parser("admin", help="An org's org admins, written on the host.")
    asub = p_admin.add_subparsers(dest="org_admin_command", required=True)
    p_add = asub.add_parser(
        "add",
        help="Make an account of the org its org admin, or with --claim print the org's "
        "owner claim, whose redeem makes whoever posts it an org admin. Audited in the org.",
    )
    p_add.add_argument("--org", required=True, help="The org")
    who = p_add.add_mutually_exclusive_group(required=True)
    who.add_argument("--subject", help="The account: its subject, as /v1/whoami shows it")
    who.add_argument(
        "--claim",
        action="store_true",
        help="Issue the org's owner claim for someone with no account yet (with no router "
        "under the ClickHouse authority)",
    )
    p_add.set_defaults(func=_cmd_admin_add)
    p_erase = osub.add_parser(
        "erase",
        help="Run a deleted org's deletion again at the next org_delete pass: it erases "
        "and counts the org's rows again, then posts the deletion again.",
    )
    p_erase.add_argument("--org", required=True, help="The deleted org")
    p_erase.set_defaults(func=_cmd_erase)


def _by() -> str:
    return f"operator:{getpass.getuser()}"


def _admin_add_refusal(claim: bool) -> str:
    """Why this deployment cannot run `loom org admin add` as asked ('' when it can)."""
    from server.core import org_admins

    if not org_admins.kept():
        return (
            "this deployment keeps no org admin rows (Postgres with no router): an org's "
            "admin there holds a token minted on the host with `loom mint-token --roles "
            "org_admin`"
        )
    if claim and not org_admins.local():
        return (
            "on a cell the owner claim lives in the router's directory, which this command "
            "does not write: sign the person in first, then pass --subject"
        )
    return ""


def _cmd_admin_add(args: argparse.Namespace) -> int:
    from server.auth import org_claims
    from server.core.errors import LoomServerError
    from server.identity.app import org_admin_changes
    from server.identity.app.orgs import claim_url

    if reason := _admin_add_refusal(args.claim):
        print(f"loom org admin add: {reason}", file=sys.stderr)
        return 2

    async def _go(_ch: Any) -> str:
        if not args.claim:
            changed = await org_admin_changes.add(args.org, args.subject, _by())
            was = "" if changed else " already"
            return f"{args.subject} is{was} an org admin of {args.org} from its next sign-in"
        row = await org_claims.directory_row(args.org)
        row, claim = await org_claims.reissue(args.org, row["version"], _by(), row=row)
        return (
            f"owner claim of org {args.org}: {claim}\n"
            f"Post it at {claim_url(row)} before {row['owner_claim_expires_at']}: its redeem "
            "makes whoever posts it an org admin. The org's earlier claim no longer redeems."
        )

    try:
        print(run_connected(_go, orgs=[args.org]))
    except LoomServerError as e:
        print(f"loom org admin add: {e.message}", file=sys.stderr)
        return 1 if e.status_code >= 500 else 2
    return 0


def _cmd_erase(args: argparse.Namespace) -> int:
    from server.erasure.app import org_delete

    if not org_delete.serves():
        print(
            "loom org erase: this deployment deletes no org (a cell, or with no router "
            "auth on under the ClickHouse authority)",
            file=sys.stderr,
        )
        return 2

    async def _go(_ch: Any) -> str:
        return await org_delete.reopen(args.org)

    try:
        print(run_connected(_go, org_free=writes("reopens a deleted org's deletion record")))
    except ValueError as e:
        print(f"loom org erase: {e}", file=sys.stderr)
        return 2
    return 0
