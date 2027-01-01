"""The `loom` parser tree and dispatch: `main` registers every command
family's subcommands in `loom --help` order, parses, and runs the chosen
command under the CLI's principal and traffic class.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli.access import _add_mint_token_parser, _add_revoke_token_parser, _cmd_claim_release
from server.cli.authority_migrate import add_parser as _add_authority_parser
from server.cli.backup import _add_backup_parser
from server.cli.cell import _add_cell_parser
from server.cli.compliance_chain import add_parser as _add_compliance_parser
from server.cli.content import _add_content_parser
from server.cli.dispatch import run_parsed
from server.cli.doctor import (
    _DOCTOR_HELP,
    _REPORT_HELP,
    _add_doctor_flags,
    _cmd_doctor,
    _cmd_report,
    _version,
)
from server.cli.governance_journal import _add_governance_journal_parser
from server.cli.hygiene import _add_namespace_hygiene_parsers, _add_namespaces_adopt_parser
from server.cli.import_brain import _add_brain_import_parser
from server.cli.import_clickgap import _add_clickgap_import_parser
from server.cli.import_native_memory import _add_native_import_parser
from server.cli.import_recall import _add_recall_import_parser
from server.cli.install import _INSTALL_HELP, _add_install_flags, _cmd_install
from server.cli.install import main as _install_main
from server.cli.login import (
    VERIFY_CHAIN,
    add_login_parsers,
    run_sdk_command,
    runs_sdk_command,
)
from server.cli.maintenance import (
    _add_activity_trivia_parser,
    _add_memory_repair_parsers,
    _add_reembed_parser,
    _add_reextract_parser,
)
from server.cli.ops import (
    _add_lexical_postings_parsers,
    _add_recalibrate_parser,
    _add_sensitivity_sweep_parser,
    _cmd_document_label_heads_fill,
    _cmd_integrity_repair,
    _cmd_lexical_stats_rebuild,
    _cmd_rechunk,
)
from server.cli.org_usage import add_parser as _add_org_usage_parser
from server.cli.reports import (
    _add_audit_namespace_parser,
    _add_deploy_delta_parser,
    _add_entity_export_parser,
    _add_mentor_parser,
    _cmd_export_actions,
)
from server.cli.restore import _add_reconcile_parser, _add_restore_cleanup_parser
from server.cli.restore_drill import _add_restore_drill_parser
from server.cli.router import _add_router_parser
from server.cli.serve import _add_serve_and_migrate_parsers
from server.cli.shell import _add_shell_client_parsers
from server.cli.tracker import (
    register_tracker_contract_check,
    register_tracker_dupcheck_fit,
    register_tracker_embed_reset,
    register_tracker_probe,
)
from server.cli.tracker_feed import register_tracker_feed
from server.cli.uninstall import add_parser as _add_uninstall_parser
from server.cli.upgrade_check import _add_upgrade_parser


def _cmd_version(_args: argparse.Namespace) -> int:
    print(_version())
    return 0


# the QA operator CLIs, registered by `main`
_TRACKER_REGISTRARS = (
    register_tracker_probe,
    register_tracker_contract_check,
    register_tracker_dupcheck_fit,
    register_tracker_embed_reset,
    register_tracker_feed,
)


# Subcommands registered by their own function (kept out of `main` for the
# function-length gate).
_SPLIT_PARSERS: tuple[Any, ...] = (
    _add_reextract_parser,
    _add_deploy_delta_parser,
    _add_entity_export_parser,
    _add_audit_namespace_parser,
    _add_mentor_parser,
)


def _add_module_parsers(sub: Any) -> None:
    """Subcommands registered by their own modules: code, decisions, knowledge,
    okf, up, ch-setup, participant, deployment, settings, secrets, signing-key,
    provider-lock, export-analytics, sql-access, instance and workers."""
    from server.cli.code import register_code_cli

    register_code_cli(sub)

    from server.cli.decisions import register_decisions_cli

    register_decisions_cli(sub)

    from server.cli.knowledge import register_knowledge_cli

    register_knowledge_cli(sub)

    from server.cli.okf import register_okf_cli

    register_okf_cli(sub)

    from server.cli.up import register_up_cli

    register_up_cli(sub)

    from server.cli.ch_setup import register_ch_setup_cli

    register_ch_setup_cli(sub)

    from server.cli.participant import register_participant_cli

    register_participant_cli(sub)

    from server.cli.deployment import register_deployment_cli

    register_deployment_cli(sub)

    from server.cli.settings_cmd import register_settings_cli

    register_settings_cli(sub)

    from server.cli.secrets import register_secrets_cli

    register_secrets_cli(sub)

    from server.cli.signing_keys import register_signing_key_cli

    register_signing_key_cli(sub)

    from server.cli.provider_lock import register_provider_lock_cli

    register_provider_lock_cli(sub)

    from server.cli.deliveries import register_deliveries_cli

    register_deliveries_cli(sub)

    from server.cli.analytics_export import register_analytics_export_cli

    register_analytics_export_cli(sub)

    from server.cli.sql_access import register_sql_access_cli

    register_sql_access_cli(sub)

    from server.cli.instance import register_instance_cli

    register_instance_cli(sub)

    from server.cli.workers_cmd import register_workers_cli

    register_workers_cli(sub)

    from server.cli.org import register_org_cli

    register_org_cli(sub)


def _add_claim_release_parser(sub: Any) -> None:
    """The `claim-release` subcommand."""
    p_release = sub.add_parser(
        "claim-release",
        help="Release a self-signup claim: revoke its grants, clear the owner, deactivate it. "
        "The name stays reserved.",
    )
    p_release.add_argument("--org", required=True, help="Org that owns the claim")
    p_release.add_argument("--namespace", required=True, help="Namespace of the claim to release")
    p_release.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the interactive confirmation prompt.",
    )
    p_release.set_defaults(func=_cmd_claim_release)


def _add_doctor_report_parsers(sub: Any) -> None:
    """The `doctor` and `report` subcommands."""
    p_doc = sub.add_parser("doctor", help=_DOCTOR_HELP)
    _add_doctor_flags(p_doc)
    p_doc.set_defaults(func=_cmd_doctor)

    p_rep = sub.add_parser("report", help=_REPORT_HELP, description=_REPORT_HELP)
    p_rep.add_argument(
        "--open",
        action="store_true",
        help="Also open the bug form in the default browser with the versions pre-filled.",
    )
    p_rep.set_defaults(func=_cmd_report)


def _add_integrity_and_stats_parsers(sub: Any) -> None:
    """The `integrity-repair`, `rechunk`, `export-actions`, `lexical-stats-rebuild` and
    `document-label-heads-fill` subcommands."""
    p_irp = sub.add_parser(
        "integrity-repair",
        help="Read the row-level integrity gauges (dim-0 rows holding "
        "a vector, tombstoned_at/status drift, active rows past valid_to) and, with "
        "--apply, re-emit the dim-0 rows with their true dimension so search can "
        "return them again. Drift, valid_to and the links that end at a deleted or "
        "expired memory are listed, not repaired.",
    )
    p_irp.add_argument("--org", default="", help="Limit the repair to one org")
    p_irp.add_argument("--namespace", default="", help="Limit the repair to one namespace")
    p_irp.add_argument("--limit", type=int, default=5000, help="Rows re-emitted per run")
    p_irp.add_argument("--show", type=int, default=20, help="Namespaces to print")
    add_apply_flags(p_irp, writes="re-emit the dim-0 rows")
    p_irp.set_defaults(func=_cmd_integrity_repair)

    p_rechunk = sub.add_parser(
        "rechunk",
        help="Cut a namespace's knowledge documents, or one source's, again from their "
        "stored text under the current window settings and embedder. A document whose "
        "windows are unchanged is left as it is; a changed one keeps the stored vector of "
        "each unchanged window and embeds only the new ones. Prints the documents, windows "
        "re-embedded and reused by content class, the cost and the duration. Files "
        "knowledge.ingest stored are skipped and named, to ingest again. Holds at the daily "
        "spend cap of the namespace, or of the mirror a mirrored source's documents live in "
        "(exit 3). Dry run by default (an estimate); --apply re-chunks.",
    )
    p_rechunk.add_argument("--org", required=True, help="Org that owns the namespace")
    p_rechunk.add_argument(
        "--namespace", required=True, help="Namespace whose knowledge documents are re-chunked"
    )
    which = p_rechunk.add_mutually_exclusive_group()
    which.add_argument(
        "--source",
        default="",
        help="Only this source's documents (in the namespace's mirror for a mirrored source)",
    )
    which.add_argument("--source-uri", default="", help="Only this document")
    p_rechunk.add_argument(
        "--json", action="store_true", help="Print the counts as one JSON object, and nothing else"
    )
    add_apply_flags(p_rechunk, writes="re-chunk the changed documents")
    p_rechunk.set_defaults(func=_cmd_rechunk)

    p_actions = sub.add_parser(
        "export-actions",
        help=(
            "Export the action schema derived from the operation registry — "
            "an MCP tools/list manifest with loom extras (json) or the Cedar "
            "schema (cedar) a policy gateway governs the surface with."
        ),
    )
    p_actions.add_argument(
        "--format",
        choices=("json", "cedar"),
        default="json",
        help="json: MCP tools/list manifest with loom extras; cedar: Cedar schema",
    )
    p_actions.add_argument("-o", "--output", default="-", help="file path, or - for stdout")
    p_actions.set_defaults(func=_cmd_export_actions)

    p_lex = sub.add_parser(
        "lexical-stats-rebuild",
        help="Recompute BM25 document frequency and the spelling counts for a namespace "
        "from its live rows (the views that fold them only see inserts; supersession and "
        "tombstones leave stale vocabulary behind), or fill the session statistics of every "
        "namespace with --backfill.",
    )
    p_lex.add_argument("--org", help="Org that owns the namespace")
    p_lex.add_argument("--namespace", help="Namespace whose lexical stats are recomputed")
    p_lex.add_argument(
        "--no-knowledge", dest="knowledge", action="store_false", help="Skip knowledge chunks"
    )
    p_lex.add_argument(
        "--no-memory",
        dest="memory",
        action="store_false",
        help="Skip memory excerpts (their BM25 statistics and spelling counts)",
    )
    p_lex.add_argument(
        "--no-sessions",
        dest="sessions",
        action="store_false",
        help="Skip recorded conversation turns and kept evidence",
    )
    p_lex.add_argument(
        "--backfill",
        action="store_true",
        help="Fill the session statistics of every namespace written before them, one "
        "namespace and month at a time; resumes where a killed run stopped",
    )
    p_lex.set_defaults(func=_cmd_lexical_stats_rebuild)

    p_heads = sub.add_parser(
        "document-label-heads-fill",
        help="Copy the rows of loom.documents into loom.document_label_heads, small "
        "namespaces together and a large one a month at a time, then write the mark the "
        "document_label_heads_copy migration reads, where that migration refused to copy "
        "them at boot. A row already copied is left out, so a stopped run resumes where it "
        "stopped.",
    )
    p_heads.set_defaults(func=_cmd_document_label_heads_fill)


def _add_version_install_demo_init_parsers(sub: Any) -> None:
    """The `version`, `install`, `demo`, `evaluate` and `init` subcommands."""
    p_ver = sub.add_parser("version", help="Print installed Loom version.")
    p_ver.set_defaults(func=_cmd_version)

    p_install = sub.add_parser("install", help=_INSTALL_HELP)
    _add_install_flags(p_install)
    p_install.set_defaults(func=_cmd_install)
    _add_uninstall_parser(sub)

    from server.cli.demo import register_demo_cli
    from server.cli.evaluate import register_evaluate_cli
    from server.cli.init import register_init_cli

    register_demo_cli(sub)
    register_evaluate_cli(sub)
    register_init_cli(sub)


def _add_sso_parsers(sub: Any) -> None:
    from server.cli.bots import register_bot_cli
    from server.cli.contracts import register_contracts_cli
    from server.cli.identity import register_identity_cli
    from server.cli.sso import register_sso_cli

    register_sso_cli(sub)
    register_bot_cli(sub)
    register_contracts_cli(sub)
    register_identity_cli(sub)


# Every subcommand `main` registers, in `loom --help` order (the order the
# parsers are added is the order argparse lists them).
# The server's `compliance` family comes first, so an SDK command of that name keeps the
# server's parser (`add_login_parsers` skips it); the SDK's commands (`SDK_COMMANDS`)
# follow, then the server package's client and operator commands.
_SUBCOMMAND_BUILDERS: tuple[Any, ...] = (
    _add_compliance_parser,
    add_login_parsers,
    _add_module_parsers,
    _add_reembed_parser,
    *_SPLIT_PARSERS,
    _add_serve_and_migrate_parsers,
    _add_memory_repair_parsers,
    _add_activity_trivia_parser,
    _add_recalibrate_parser,
    _add_clickgap_import_parser,
    _add_recall_import_parser,
    _add_brain_import_parser,
    _add_native_import_parser,
    _add_claim_release_parser,
    _add_mint_token_parser,
    _add_revoke_token_parser,
    _add_sso_parsers,
    _add_doctor_report_parsers,
    _add_namespace_hygiene_parsers,
    _add_reconcile_parser,
    _add_restore_cleanup_parser,
    _add_governance_journal_parser,
    _add_backup_parser,
    _add_content_parser,
    _add_restore_drill_parser,
    _add_upgrade_parser,
    _add_authority_parser,
    _add_org_usage_parser,
    _add_router_parser,
    _add_cell_parser,
    *_TRACKER_REGISTRARS,
    _add_namespaces_adopt_parser,
    _add_sensitivity_sweep_parser,
    _add_integrity_and_stats_parsers,
    _add_lexical_postings_parsers,
    _add_version_install_demo_init_parsers,
    _add_shell_client_parsers,
)


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if runs_sdk_command(raw):
        # Before the checkout's .env, which describes the server and would
        # otherwise override the user's own session (LOOM_API_KEY, LOOM_BASE_URL).
        return run_sdk_command(raw)
    if raw[:2] == VERIFY_CHAIN:
        # Parsed alone, without building every server command's parser.
        from server.cli import compliance_chain

        return compliance_chain.main(raw[2:])
    if raw[:1] == ["install"]:
        return _install_main(raw[1:])
    parser = argparse.ArgumentParser(
        prog="loom",
        description="Loom — vendor-neutral agent memory plane on ClickHouse. `compliance` "
        "and the SDK's commands, from `login`, come first; the server package's client and "
        "operator commands follow.",
    )
    parser.add_argument("--version", action="version", version=f"loom {_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    for _add_parsers in _SUBCOMMAND_BUILDERS:
        _add_parsers(sub)
    return run_parsed(parser.parse_args(argv))
