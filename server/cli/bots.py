"""`loom bot create | list | disable`: bots and CI jobs that get tokens (an
hour, or what the request asks up to the bot's maximum) by proving a key or
their CI platform's identity, never a long-lived secret
(server/auth/machines.py, server/identity/app/account_admin.py)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.cli._ch import reads, revokes, run_connected

if TYPE_CHECKING:
    from server.auth.machines import Machine


def register_bot_cli(sub: Any) -> None:
    from server.auth import machines
    from server.core.principals import READS_AS_MAX_LABELS

    p_bot = sub.add_parser(
        "bot", help="Bots and CI jobs that sign in with a key or their CI's identity."
    )
    bot = p_bot.add_subparsers(dest="subcommand", required=True)
    p_create = bot.add_parser(
        "create",
        help="Register a bot: its namespaces, and a key (--generate-key or --public-key) "
        "and/or a CI trust (--issuer, --audience, --claim), or a public client that holds "
        "neither (--public-client, --client-id-url). Its tokens are for sa:<name>; "
        "with --agent-claim, each agent the trust's tokens name gets sa:<name>:<agent> and "
        "its own namespace <name>-<agent>. Exits 2 when it is refused, with nothing saved, "
        "and 3 when it failed once the save may have begun: the key file stays, and the "
        "message names the run that finishes it.",
    )
    p_create.add_argument(
        "--name", required=True, help="Its client_id: lower-case letters, digits, '-'"
    )
    p_create.add_argument("--org", required=True)
    p_create.add_argument(
        "--namespace-role",
        action="append",
        default=[],
        metavar="NS=ROLE",
        help="viewer|writer|admin on a namespace (repeatable; first = searched first); "
        "with --agent-claim, what every agent shares beside its own",
    )
    key = p_create.add_mutually_exclusive_group()
    key.add_argument(
        "--generate-key", metavar="PATH", help="Write a new P-256 private key here (0600)"
    )
    key.add_argument(
        "--public-key",
        metavar="PATH",
        help="The bot's own public key, a PEM file (P-256, Ed25519 or RSA)",
    )
    p_create.add_argument(
        "--issuer", default="", help="CI trust: the platform's OIDC issuer (https)"
    )
    p_create.add_argument(
        "--audience", default="", help="CI trust: the OIDC audience its token must name"
    )
    p_create.add_argument(
        "--claim",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="CI trust: a claim the token must carry; VALUE ending in * matches a prefix "
        "(repeatable; at least one, e.g. sub=repo:org/repo:ref:refs/heads/main)",
    )
    p_create.add_argument(
        "--jwks-uri",
        default="",
        help="CI trust: where the issuer publishes its keys (https), when its OIDC "
        "discovery is not reachable from Loom",
    )
    p_create.add_argument(
        "--max-token-age",
        type=int,
        default=3600,
        metavar="SECONDS",
        help="CI trust: the longest a workload token may live (exp less iat) to be taken",
    )
    p_create.add_argument(
        "--max-access-token-ttl",
        type=int,
        default=machines.TOKEN_TTL,
        metavar="SECONDS",
        help="The longest token the bot is issued when its request asks (expires_in, 60 to "
        "86400); unasked, a token lives an hour, or this when it is shorter",
    )
    p_create.add_argument(
        "--max-agents",
        type=int,
        default=1000,
        help="With --agent-claim: how many agents the trust may make",
    )
    p_create.add_argument(
        "--agent-claim",
        default="",
        metavar="CLAIM",
        help="CI trust: the claim naming the agent (e.g. agent_id); each agent gets its own "
        "subject and namespace, made on its first sign-in",
    )
    p_create.add_argument(
        "--platform-admin",
        action="store_true",
        help="Its tokens carry the platform_admin role, which spans every org; it takes no "
        "--namespace-role and no --agent-claim",
    )
    p_create.add_argument("--read-only", action="store_true", help="Every role capped at viewer")
    p_create.add_argument(
        "--grants-only",
        nargs="?",
        const="viewer",
        choices=("viewer", "writer"),
        metavar="MAX_ROLE",
        help="Manages grants for persons up to MAX_ROLE (default viewer) and reads nothing",
    )
    p_create.add_argument(
        "--acting-for",
        choices=("attribution", "strict"),
        default="attribution",
        help="strict: acting for a person reads only what that person may read, within the "
        "bot's roles",
    )
    p_create.add_argument(
        "--require-audience",
        action="store_true",
        help="Answer audience: refuse this bot's calls that answer content and name no audience",
    )
    _add_delegation_args(p_create)
    p_create.add_argument(
        "--reads-as",
        action="append",
        default=[],
        metavar="LABEL",
        help="An identity label a namespace admin may map, on a mirrored source, to "
        f"principals its lists name (repeatable, at most {READS_AS_MAX_LABELS})",
    )
    p_create.add_argument(
        "--audience-groups",
        action="append",
        default=[],
        metavar="GROUP",
        help="Group audience: a group whose membership this bot may check with "
        "identity.members_in; repeatable",
    )
    p_create.add_argument(
        "--dry-run",
        action="store_true",
        help="Save nothing: print, for each --reads-as label, each source that maps it, the "
        "principals it maps to there and how many of the source's copies each list names",
    )
    p_create.add_argument(
        "--companion-writer",
        default="",
        metavar="NAME",
        help="The bot of the same org that writes what this bot reads: a read-only bot's "
        "reads are then recorded, so the companion's writes can be labelled from them",
    )
    p_create.add_argument(
        "--declares-derivation",
        action="store_true",
        help="The bot declares what each of its writes derives from",
    )
    p_create.add_argument(
        "--isolates-contexts",
        action="store_true",
        help="The bot's host keeps the people and audiences it reads for apart: each write "
        "is attributed to the per-item reads made for its own delegating person and audience",
    )
    p_create.add_argument(
        "--replace",
        action="store_true",
        help="Replace a bot of the same name; its earlier tokens end",
    )
    p_create.add_argument(
        "--clear-flags",
        action="store_true",
        help="Over a saved bot (--replace, or a disabled one of the name): drop the flags and "
        "attributes it carries that this command leaves out",
    )
    p_create.set_defaults(func=_cmd_create)
    p_list = bot.add_parser("list", help="Every bot, active or disabled.")
    p_list.set_defaults(func=_cmd_list)
    p_disable = bot.add_parser(
        "disable",
        help="Refuse its proofs, and revoke the tokens it holds and the consents people gave it.",
    )
    p_disable.add_argument("--name", required=True)
    p_disable.set_defaults(func=_cmd_disable)


def _add_delegation_args(p_create: Any) -> None:
    """The flags of a bot that reads as the people who approve it: a delegating bot's
    and a public client's."""
    from server.auth import oauth

    p_create.add_argument(
        "--delegation",
        choices=["consented"],
        default="",
        help="It may ask people for consent to read as them, through a link it sends each; "
        "it needs a key and at least one --redirect-uri",
    )
    p_create.add_argument(
        "--redirect-uri",
        action="append",
        default=[],
        metavar="URL",
        help="With --delegation: where a person who answers is sent back, an https URL "
        f"(repeatable, at most {oauth.MAX_REDIRECT_URIS}); a consent link names one of them "
        "exactly",
    )
    p_create.add_argument(
        "--public-client",
        action="store_true",
        help="A client on a person's device that holds no key: it reads as each person who "
        "signs in and approves it; needs --client-id-url, and takes no key or CI trust",
    )
    p_create.add_argument(
        "--client-id-url",
        default="",
        metavar="URL",
        help="With --public-client: the https URL of its client ID metadata document, "
        "fetched only from a host in outbound_hosts_allowlist and compared as given",
    )


# What `--isolates-contexts` costs, printed when a bot is created with it.
ISOLATES_CONTEXTS_COST = (
    "Writes are attributed only within the delegating person and audience that read; "
    "declare it only for a bot whose host keeps those contexts apart."
)


def _fail(message: str, code: int = 2) -> int:
    print(f"  ✗ {message}", file=sys.stderr)
    return code


def _bot_from_args(args: argparse.Namespace) -> tuple[bytes, Machine]:
    """(the new private key to write, b"" without --generate-key; the bot row the
    arguments describe). Raises OSError for an unreadable --public-key and ValueError
    for a bot the arguments cannot make."""
    from server.auth import machines
    from server.identity.app import account_admin

    private, public = machines.generate_key() if args.generate_key else (b"", b"")
    if args.public_key:
        public = Path(args.public_key).read_bytes()
    bot = account_admin.bot_from(
        name=args.name,
        org=args.org,
        namespace_roles=args.namespace_role,
        public_key_pem=public.decode(),
        issuer=args.issuer,
        audience=args.audience,
        claims=args.claim,
        agent_claim=args.agent_claim,
        jwks_uri=args.jwks_uri,
        max_token_s=args.max_token_age,
        max_agents=args.max_agents,
        max_access_token_s=args.max_access_token_ttl,
        platform_admin=args.platform_admin,
        read_only=args.read_only,
        grants_only=args.grants_only is not None,
        grants_only_max_role=args.grants_only or "viewer",
        acting_for=args.acting_for,
        require_audience=args.require_audience,
        delegation=args.delegation,
        redirect_uris=args.redirect_uri,
        reads_as=args.reads_as,
        audience_groups=args.audience_groups,
        companion_writer=args.companion_writer,
        declares_derivation=args.declares_derivation,
        isolates_contexts=args.isolates_contexts,
        public_client=args.public_client,
        client_id_url=args.client_id_url,
    )
    return private, bot


def _print_created(args: argparse.Namespace, bot: Machine, replaced: Machine | None) -> None:
    """Prints what the saved `bot` signs in with, what it carries, and what replacing
    `replaced` (None: nothing replaced) ended."""
    from server.auth import bot_flags, machines
    from server.settings import settings

    subject = machines.subject(args.name)
    if bot["public_client"]:
        print(
            f"bot {args.name}: client_id {bot['client_id_url']} in {args.org}; "
            "its tokens read as each person who approves it"
        )
    else:
        print(f"bot {args.name}: tokens for {subject} in {args.org}")
    if bot.get("platform_admin", False):
        print("  ! platform_admin: its tokens act in every org")
    if bot["public_keys"]:
        key_file = args.generate_key or "<its private key>"
        print(f"  key:  LOOM_CLIENT_ID={args.name} LOOM_CLIENT_KEY_FILE={key_file}")
    if bot["issuer"]:
        print(f"  CI:   LOOM_CLIENT_ID={args.name} LOOM_WORKLOAD_AUDIENCE={args.audience}")
    if flags := bot_flags.label(bot_flags.from_row(bot)):
        print(f"  flags: {flags}")
    if bot["isolates_contexts"]:
        print(f"  ! isolates_contexts: {ISOLATES_CONTEXTS_COST}")
    if bot["delegation"]:
        print(f"  delegation: {bot['delegation']}, back to {', '.join(bot['redirect_uris'])}")
    if bot["reads_as"]:
        print(f"  labels: {', '.join(bot['reads_as'])}")
    if bot["audience_groups"]:
        print(f"  audience groups: {', '.join(bot['audience_groups'])}")
    if replaced is not None:
        # A key rotation says what it cut; a delegating bot opens new tokens itself.
        again = (
            ", its delegation tokens included; it exchanges each person's grant again"
            if bot_flags.from_row(replaced).delegation == "consented"
            else ""
        )
        print(f"  earlier tokens of {subject} ended{again}")
    if args.acting_for == "strict" and subject not in settings.trusted_callers_set:
        print(f"  ! acting_for strict: add {subject} to trusted_callers for it to act for people")


def _cmd_create(args: argparse.Namespace) -> int:
    return _dry_run(args) if args.dry_run else _create(args)


def _create(args: argparse.Namespace) -> int:
    from server.auth import revocation
    from server.auth.client_metadata import ClientIdUrlTaken, ClientMetadataRefused
    from server.auth.grant_claims import NotClaimed
    from server.core.errors import GrantBusyError, OverloadedError
    from server.identity.app import account_admin

    try:
        private, bot = _bot_from_args(args)
    except (OSError, ValueError) as e:
        return _fail(str(e))

    async def _run(ch: Any) -> int:
        # A replace writes a cutoff among the revocations.
        await revocation.require_copied()
        if args.generate_key:
            # Never over an existing file, and gone again if the bot is refused.
            try:
                fd = os.open(args.generate_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except OSError as e:
                return _fail(str(e))
            with os.fdopen(fd, "wb") as f:
                f.write(private)
        try:
            replaced = await account_admin.create_bot(
                bot,
                by=f"cli:{getpass.getuser()}",
                replace=args.replace,
                clear_flags=args.clear_flags,
            )
        except account_admin.SaveUnfinished as e:  # it may stand on the key: keep it
            # A run with the same --generate-key path would refuse the file it keeps.
            again = (
                "--replace and another --generate-key path" if args.generate_key else "--replace"
            )
            kept = f"; its key stays in {args.generate_key}" if args.generate_key else ""
            return _fail(f"{e}{kept}: run this again with {again}", 3)  # not a refusal's 2
        # Anything else came before the save: the key is worth nothing.
        except (
            ValueError,
            GrantBusyError,
            NotClaimed,
            OverloadedError,
            ClientMetadataRefused,
            ClientIdUrlTaken,
        ) as e:
            _drop(args.generate_key)
            return _fail(str(e))
        except Exception:
            _drop(args.generate_key)
            raise
        _print_created(args, bot, replaced)
        return 0

    return run_connected(_run, orgs=(args.org,))


def _dry_run(args: argparse.Namespace) -> int:
    """What the bot's --reads-as labels would read as, as `bots.create`'s dry run answers
    it with no view to cut; nothing is saved."""
    from server.identity.app import account_admin
    from server.knowledge.app import source_reads_as

    try:
        labels = account_admin.labels_checked(args.reads_as)
    except ValueError as e:
        return _fail(str(e))
    if not labels:
        return _fail("--dry-run shows what --reads-as labels read as: name at least one")

    async def _run(ch: Any) -> int:
        mapped, complete = await source_reads_as.preview(
            args.org, labels, hidden=[], scope="", scope_params={}
        )
        for row in mapped:
            print(f"  {row['label']}:" + ("" if row["sources"] else " mapped on no source"))
            for src in row["sources"]:
                print(f"    {src['namespace']}/{src['name']}")
                for t in src["targets"]:
                    print(f"      {t['target']}  {_counted(t)}")
        if not complete:
            print("  ! more sources map these labels than this lists")
        return 0

    return run_connected(_run, orgs=(args.org,))


# Why a dry run counts no copy for a target, by its `refused`: it admits nothing.
_REFUSED = {
    "reads_as_person": "a person: admits nothing",
    "unchecked": "not checked: admits nothing until its lookup answers",
}


def _counted(target: dict[str, Any]) -> str:
    """A dry run's target as printed: its copies, or why it has none or was not counted."""
    if refused := target.get("refused"):
        return _REFUSED[refused]
    if (n := target["items"]) is None:
        return "not counted: past what one dry run reads"
    return f"{n} item" if n == 1 else f"{n} items"


def _drop(key_file: str | None) -> None:
    if key_file:
        os.remove(key_file)


def _cmd_list(args: argparse.Namespace) -> int:
    from server.auth import bot_flags, machines

    async def _run(ch: Any) -> int:
        for r in await machines.listed():
            row_flags = bot_flags.from_row(r)
            proofs = ["key"] * bool(r["has_key"]) + [f"CI {r['issuer']}"] * bool(r["issuer"])
            proofs += [f"agents by {r['agent_claim']}"] * bool(r["agent_claim"])
            proofs += [f"client {row_flags.client_id_url}"] * row_flags.public_client
            ttl = int(r["max_access_token_s"])
            limit = f"  max access token {ttl} s" * (ttl != machines.TOKEN_TTL)
            state = "active" if r["active"] else "disabled"
            roles = ", ".join(f"{ns}={role}" for ns, role in r["ns_roles"])
            roles = "platform_admin (every org)" if r.get("platform_admin") else roles
            flags = bot_flags.label(row_flags)
            labels = ", ".join(row_flags.reads_as)
            groups = ", ".join(row_flags.audience_groups)
            shown = " + ".join(proofs) + limit + (f"  {flags}" if flags else "")
            shown += f"  labels: {labels}" if labels else ""
            shown += f"  audience groups: {groups}" if groups else ""
            print(f"  {r['name']:<24} {state:<8} {r['org']:<16} {roles:<40} {shown}")
        return 0

    return run_connected(_run, org_free=reads("lists this cell's bots"))


def _cmd_disable(args: argparse.Namespace) -> int:
    from server.auth import revocation
    from server.identity.app import account_admin

    async def _run(ch: Any) -> int:
        await revocation.require_copied()  # a disable writes a cutoff among them
        if not await account_admin.disable_bot(args.name, by=f"cli:{getpass.getuser()}"):
            return _fail(f"no bot {args.name!r}")
        print(f"bot {args.name} disabled; its tokens and the consents people gave it are revoked")
        return 0

    return run_connected(
        _run,
        org_free=revokes("disables a bot of this cell and revokes its tokens and consents"),
    )
