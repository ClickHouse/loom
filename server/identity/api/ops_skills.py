"""The `skill` operations the registry serves; wire models are in models_skills.py."""

from __future__ import annotations

from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillCheckOutput,
    SkillDecideInput,
    SkillDecideOutput,
    SkillDeleteInput,
    SkillDeleteOutput,
    SkillForkInput,
    SkillForkOutput,
    SkillGetInput,
    SkillGetOutput,
    SkillListInput,
    SkillListOutput,
    SkillReviewInput,
    SkillReviewOutput,
    SkillSaveInput,
    SkillSaveOutput,
    SkillUsageInput,
    SkillUsageOutput,
)
from server.identity.app.skill_decide import handle_skill_decide, handle_skill_review
from server.identity.app.skill_delete import handle_skill_delete
from server.identity.app.skill_fork import fork_audit_subject, handle_skill_fork
from server.identity.app.skill_save import handle_skill_save, save_audit_subject
from server.identity.app.skill_usage import handle_skill_usage
from server.identity.app.skills import handle_skill_check, handle_skill_get, handle_skill_list
from server.operations.base import Operation, Role, no_dry_run
from server.operations.reply_shape import OFFSET, ReplyShape

skill_check = Operation(
    name="skill.check",
    maturity="experimental",
    input_model=SkillCheckInput,
    output_model=SkillCheckOutput,
    handler=handle_skill_check,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Cut where the reply is largest, with no continuation: a `next` repeats the call's
    # arguments, and this call's are the folder it checks, up to 256 files.
    reply_shape=ReplyShape(kind="items", narrow=("files",)),
)

skill_list = Operation(
    name="skill.list",
    maturity="experimental",
    input_model=SkillListInput,
    output_model=SkillListOutput,
    handler=handle_skill_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

skill_get = Operation(
    name="skill.get",
    maturity="experimental",
    input_model=SkillGetInput,
    output_model=SkillGetOutput,
    handler=handle_skill_get,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # `SKILL.md` is served first, as `content` or, for a revision that is not published,
    # `unserved_content`, then the files and the lists that grow with the skill; a cut
    # continues by replay.
    reply_shape=ReplyShape(
        kind="items",
        paths=("files", "unserved_files", "operations", "evidence", "history", "approvals"),
        lead=("content", "unserved_content"),
        narrow=("include_files", "path", "history", "include_evidence"),
        resume=OFFSET,
    ),
)

skill_save = Operation(
    name="skill.save",
    maturity="experimental",
    input_model=SkillSaveInput,
    output_model=SkillSaveOutput,
    handler=handle_skill_save,
    # A retry of a save that landed finds its own files as the latest revision and
    # writes nothing.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=save_audit_subject,
)

skill_fork = Operation(
    name="skill.fork",
    maturity="experimental",
    input_model=SkillForkInput,
    output_model=SkillForkOutput,
    handler=handle_skill_fork,
    # A retry of a fork that landed finds the files and the original recorded on the
    # latest revision and writes nothing.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=fork_audit_subject,
)

skill_delete = Operation(
    name="skill.delete",
    maturity="experimental",
    input_model=SkillDeleteInput,
    output_model=SkillDeleteOutput,
    handler=handle_skill_delete,
    # A repeat of a delete that landed deletes nothing more: it checks the removal.
    idempotent=True,
    required_role=Role.ADMIN,
    # The handler writes the op's one audit row, strictly and before the delete. The
    # transport's row is written after the handler and is fail-open.
    audit=False,
)

skill_decide = Operation(
    name="skill.decide",
    maturity="experimental",
    input_model=SkillDecideInput,
    output_model=SkillDecideOutput,
    handler=handle_skill_decide,
    # A repeat of a decision that landed finds the skill in the state asked and writes
    # nothing.
    idempotent=True,
    required_role=Role.ADMIN,
    # The handler writes the op's one audit row, strictly and before the decision. The
    # transport's row is written after the handler and is fail-open.
    audit=False,
    # A dry run keeps no stored answer: it answers what the handler alone judges (the
    # transition, the publish rule, the evidence), so a keyed dry run sent again is judged
    # again. A decision that landed keeps its stored answer.
    keeps_answer=no_dry_run,
)

# `replays=False`: only a person's own call reviews, which the handler alone checks, so a
# keyed call sent again is decided again: it writes nothing and answers the approval or
# the publication the first call left.
skill_review = Operation(
    name="skill.review",
    maturity="experimental",
    input_model=SkillReviewInput,
    output_model=SkillReviewOutput,
    handler=handle_skill_review,
    required_role=Role.WRITER,
    idempotent=True,
    # The handler waits for the audit row before recording either act.
    audit=False,
    replays=False,
)

skill_usage = Operation(
    name="skill.usage",
    maturity="experimental",
    input_model=SkillUsageInput,
    output_model=SkillUsageOutput,
    handler=handle_skill_usage,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [
    skill_check,
    skill_list,
    skill_get,
    skill_save,
    skill_fork,
    skill_delete,
    skill_decide,
    skill_review,
    skill_usage,
]
