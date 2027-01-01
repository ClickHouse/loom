"""The `knowledge.source.*` operation declarations; their wire models are in
`models_sources`. Each op is addressed by the namespace the source's documents
live in, so the transport's namespace gate decides: readers list, inspect and
parse links; writers manage their connected sources, shared sources require
namespace administration inside the handler, and an administrator assigns a source to a
worker subject. A source's exclusion list is changed by whoever may remove the
source."""

from __future__ import annotations

from server.knowledge.api.models_presenters import (
    KnowledgeSourcePresenterSetInput,
    KnowledgeSourcePresenterSetOutput,
)
from server.knowledge.api.models_source_locate import (
    KnowledgeSourceLocateInput,
    KnowledgeSourceLocateOutput,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceAddOutput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceCheckOutput,
    KnowledgeSourceConsolidateInput,
    KnowledgeSourceConsolidateOutput,
    KnowledgeSourceExcludeInput,
    KnowledgeSourceExcludeOutput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceListInput,
    KnowledgeSourceListOutput,
    KnowledgeSourceParseLinksInput,
    KnowledgeSourceParseLinksOutput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceRemoveOutput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceRotateOutput,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRetentionOutput,
    KnowledgeSourceSetRulesInput,
    KnowledgeSourceSetRulesOutput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceSyncNowOutput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
    KnowledgeSourceWorkerAssignPreviewOutput,
)
from server.knowledge.app.assigned_sources import (
    assign_person_fields,
    handle_knowledge_source_worker_assign,
    handle_knowledge_source_worker_assign_preview,
    worker_assign_audit_subject,
)
from server.knowledge.app.consolidate import (
    consolidate_audit_namespace,
    consolidate_audit_subject,
    handle_knowledge_source_consolidate,
)
from server.knowledge.app.presenters import (
    handle_knowledge_source_presenter_set,
    presenter_set_audit_namespace,
    presenter_set_audit_subject,
)
from server.knowledge.app.source_controls import (
    handle_knowledge_source_set_retention,
    set_retention_audit_subject,
)
from server.knowledge.app.source_exclusions import (
    exclude_audit_subject,
    handle_knowledge_source_exclude,
)
from server.knowledge.app.source_locate import handle_knowledge_source_locate
from server.knowledge.app.source_set_rules import (
    handle_knowledge_source_set_rules,
    set_rules_audit_subject,
)
from server.knowledge.app.sources import (
    handle_knowledge_source_add,
    handle_knowledge_source_check,
    handle_knowledge_source_inspect,
    handle_knowledge_source_list,
    handle_knowledge_source_parse_links,
    handle_knowledge_source_remove,
    handle_knowledge_source_rotate,
    handle_knowledge_source_sync_now,
    handle_knowledge_source_update,
    sent_options,
    source_add_audit_subject,
    source_remove_audit_subject,
    source_rotate_audit_subject,
    source_update_audit_subject,
)
from server.knowledge.domain import kinds
from server.operations.base import Operation, Role, no_dry_run


def _update_person_fields(input: KnowledgeSourceUpdateInput) -> tuple[str, ...]:
    # The refusal says what to do for the first field: a confirmation names its own place.
    named = ["confirm_channels"] if input.confirm_channels else []
    if input.members_notified:
        named.append("members_notified")
    if (input.config or {}).get("participants_notified") is True:
        named.append("participants_notified")
    # A new reaction removes stored threads; clearing one ('' or ':') removes nothing.
    if input.optout_reaction and input.optout_reaction.strip(" :"):
        named.append("optout_reaction")
    named += sorted(k for k in sent_options(input.kind_options) if k in kinds.PERSON_ONLY)
    # What a source does with the credentials its documents hold is an admin's choice.
    if input.secret_policy is not None:
        named.append("secret_policy")
    if input.secret_allow_patterns is not None:
        named.append("secret_allow_patterns")
    # Whose messages and which threads a chat source keeps out of its copies is an admin's
    # choice too.
    if input.exclude_authors is not None:
        named.append("exclude_authors")
    if input.bot_threads is not None:
        named.append("bot_threads")
    # Which bots read a mirrored source's documents is a namespace admin's choice.
    if input.reads_as is not None:
        named.append("reads_as")
    # Trusting the org's directory for a source's groups widens who reads its copies.
    if input.group_evidence is not None:
        named.append("group_evidence")
    # Which bots read a source's per-item copies under a group audience, and who answers
    # for each binding, is a namespace admin's own act.
    if input.audience_admission is not None:
        named.append("audience_admission")
    # Why a source of another tier than the deployment's belongs here is an admin's word.
    if input.tier_override_reason is not None:
        named.append("tier_override_reason")
    # Which hosts a source's writes fetch pages from is an admin's choice; turning it off
    # is not.
    if input.unfurl is not None and input.unfurl.hosts:
        named.append("unfurl")
    # Who may publish rows drawn from the source's items is an admin's choice.
    if input.disclosure is not None:
        named.append("disclosure")
    return tuple(named)


def _remove_person_fields(input: KnowledgeSourceRemoveInput) -> tuple[str, ...]:
    # Removing every copy for good cannot be undone; a removal that keeps them can be.
    return ("delete_documents",) if input.delete_documents else ()


def _exclude_person_fields(input: KnowledgeSourceExcludeInput) -> tuple[str, ...]:
    # The handler refuses privacy mode; MCP names where a person removes for good.
    return ("mode",) if input.mode == "privacy" else ()


knowledge_source_list = Operation(
    name="knowledge.source.list",
    maturity="experimental",
    input_model=KnowledgeSourceListInput,
    output_model=KnowledgeSourceListOutput,
    handler=handle_knowledge_source_list,
    idempotent=True,
    required_role=Role.VIEWER,
)
knowledge_source_inspect = Operation(
    name="knowledge.source.inspect",
    maturity="experimental",
    input_model=KnowledgeSourceInspectInput,
    output_model=KnowledgeSourceInspectOutput,
    handler=handle_knowledge_source_inspect,
    idempotent=True,
    required_role=Role.VIEWER,
)
knowledge_source_add = Operation(
    name="knowledge.source.add",
    maturity="experimental",
    input_model=KnowledgeSourceAddInput,
    output_model=KnowledgeSourceAddOutput,
    handler=handle_knowledge_source_add,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=source_add_audit_subject,
)
knowledge_source_update = Operation(
    name="knowledge.source.update",
    maturity="experimental",
    input_model=KnowledgeSourceUpdateInput,
    output_model=KnowledgeSourceUpdateOutput,
    handler=handle_knowledge_source_update,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=source_update_audit_subject,
    person_fields=_update_person_fields,
    # A dry run previews a `reads_as` mapping or a profile from what the caller may read
    # now and changes nothing: a retry sent with its key runs it again.
    keeps_answer=no_dry_run,
)
# No store request and nothing written: a reader may preview what links name.
knowledge_source_parse_links = Operation(
    name="knowledge.source.parse_links",
    maturity="experimental",
    input_model=KnowledgeSourceParseLinksInput,
    output_model=KnowledgeSourceParseLinksOutput,
    handler=handle_knowledge_source_parse_links,
    idempotent=True,
    required_role=Role.VIEWER,
)
# Nothing written and no upstream call: it answers from stored state what a namespace
# admin may see of each document a link names. Above the viewer floor, so not read-only.
knowledge_source_locate = Operation(
    name="knowledge.source.locate",
    maturity="experimental",
    input_model=KnowledgeSourceLocateInput,
    output_model=KnowledgeSourceLocateOutput,
    handler=handle_knowledge_source_locate,
    idempotent=True,
    required_role=Role.ADMIN,
    # An answer names what the caller is admitted to now; a retry reads again.
    replays=False,
)
# The owner may probe their connection; other callers need namespace administration.
knowledge_source_check = Operation(
    name="knowledge.source.check",
    maturity="experimental",
    input_model=KnowledgeSourceCheckInput,
    output_model=KnowledgeSourceCheckOutput,
    handler=handle_knowledge_source_check,
    idempotent=True,
    required_role=Role.WRITER,
)
knowledge_source_rotate = Operation(
    name="knowledge.source.rotate",
    maturity="experimental",
    input_model=KnowledgeSourceRotateInput,
    output_model=KnowledgeSourceRotateOutput,
    handler=handle_knowledge_source_rotate,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=source_rotate_audit_subject,
)
knowledge_source_remove = Operation(
    name="knowledge.source.remove",
    maturity="experimental",
    input_model=KnowledgeSourceRemoveInput,
    output_model=KnowledgeSourceRemoveOutput,
    handler=handle_knowledge_source_remove,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=source_remove_audit_subject,
    person_fields=_remove_person_fields,
)
knowledge_source_sync_now = Operation(
    name="knowledge.source.sync_now",
    maturity="experimental",
    input_model=KnowledgeSourceSyncNowInput,
    output_model=KnowledgeSourceSyncNowOutput,
    handler=handle_knowledge_source_sync_now,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)
# The handler requires what a removal of the source does. Not idempotent: a repeated
# call answers what it retired itself, which a copy written since changes.
knowledge_source_exclude = Operation(
    name="knowledge.source.exclude",
    maturity="experimental",
    input_model=KnowledgeSourceExcludeInput,
    output_model=KnowledgeSourceExcludeOutput,
    handler=handle_knowledge_source_exclude,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=exclude_audit_subject,
    person_fields=_exclude_person_fields,
)
# An administrator, never the worker subject itself. Not idempotent: each call compares
# what is stored with what it is sent, and a resend under the same idempotency key is
# answered with the first call's answer.
knowledge_source_worker_assign = Operation(
    name="knowledge.source.worker_assign",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerAssignInput,
    output_model=KnowledgeSourceWorkerAssignOutput,
    handler=handle_knowledge_source_worker_assign,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=worker_assign_audit_subject,
    # Binding a worker profile by its digest is a person's act: MCP serves a call that
    # keeps the digest the source is assigned and refuses one that binds another.
    person_fields=assign_person_fields,
)
# The assignment's checks with no write, no lease and no audit row: a resend only reads
# again. `replays=False`: the answer is a read under the caller's access now.
knowledge_source_worker_assign_preview = Operation(
    name="knowledge.source.worker_assign_preview",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerAssignPreviewInput,
    output_model=KnowledgeSourceWorkerAssignPreviewOutput,
    handler=handle_knowledge_source_worker_assign_preview,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=False,
    replays=False,
)
# A namespace admin; not on MCP. Not idempotent: a confirm opens a pending change once,
# and a repeat answers change_pending.
knowledge_source_set_retention = Operation(
    name="knowledge.source.set_retention",
    maturity="experimental",
    input_model=KnowledgeSourceSetRetentionInput,
    output_model=KnowledgeSourceSetRetentionOutput,
    handler=handle_knowledge_source_set_retention,
    idempotent=False,
    required_role=Role.ADMIN,
    destructive=True,
    audit=True,
    audit_subject=set_retention_audit_subject,
)
# A namespace admin; not on MCP. Not idempotent: a confirm writes each added rule once,
# and a repeat answers the stored rule's id.
knowledge_source_set_rules = Operation(
    name="knowledge.source.set_rules",
    maturity="experimental",
    input_model=KnowledgeSourceSetRulesInput,
    output_model=KnowledgeSourceSetRulesOutput,
    handler=handle_knowledge_source_set_rules,
    idempotent=False,
    required_role=Role.ADMIN,
    destructive=True,
    audit=True,
    audit_subject=set_rules_audit_subject,
)
# A person presents their own connected account to an observed source, or stops: only
# from their own sign-in session over HTTP, never over MCP. Addressed by the source's id;
# the handler checks the session's reach and the person's own role on the source's
# collection and answers a source they may not present to as missing. Not idempotent: each
# call writes a new version of the person's row; no stored answer, since a present is
# decided under the person's access now.
knowledge_source_presenter_set = Operation(
    name="knowledge.source.presenter_set",
    maturity="experimental",
    input_model=KnowledgeSourcePresenterSetInput,
    output_model=KnowledgeSourcePresenterSetOutput,
    handler=handle_knowledge_source_presenter_set,
    idempotent=False,
    required_role=Role.VIEWER,
    row_scoped=True,
    audit=True,
    audit_subject=presenter_set_audit_subject,
    audit_namespace=presenter_set_audit_namespace,
    replays=False,
)

# An org admin's own act over HTTP, hidden from MCP: the handler admits an org admin who
# administers every namespace named, so the gate checks the org role alone. Not
# idempotent: a confirm retires registrations. No stored answer: a dry run reads who
# loses reach under the grants now, and a confirm sent again repeats no finished step.
knowledge_source_consolidate = Operation(
    name="knowledge.source.consolidate",
    maturity="experimental",
    input_model=KnowledgeSourceConsolidateInput,
    output_model=KnowledgeSourceConsolidateOutput,
    handler=handle_knowledge_source_consolidate,
    idempotent=False,
    required_role=Role.ORG_ADMIN,
    skip_namespace_authz=True,
    destructive=True,
    audit=True,
    audit_subject=consolidate_audit_subject,
    audit_namespace=consolidate_audit_namespace,
    replays=False,
    client_timeout_s=300,
)

OPERATIONS: list[Operation] = [
    knowledge_source_list,
    knowledge_source_inspect,
    knowledge_source_add,
    knowledge_source_update,
    knowledge_source_parse_links,
    knowledge_source_locate,
    knowledge_source_check,
    knowledge_source_rotate,
    knowledge_source_remove,
    knowledge_source_sync_now,
    knowledge_source_exclude,
    knowledge_source_worker_assign,
    knowledge_source_worker_assign_preview,
    knowledge_source_set_retention,
    knowledge_source_set_rules,
    knowledge_source_presenter_set,
    knowledge_source_consolidate,
]
