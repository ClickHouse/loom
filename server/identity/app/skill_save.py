"""`skill.save`: a checked skill folder becomes the next draft revision of a namespace's
skill.

A save is one `save` row in `loom.skills`. The folder is checked first
(`skills.checked`, the rules of `skill.check`), and a folder that breaks a rule stores
nothing. The read of what the namespace holds, the rules that read it
(`server.identity.domain.skill_drafts`) and the insert run under a deployment-wide claim
on the namespace's skills, so two replicas cannot both pass the compare-and-set or a
bound. A retry of a save that landed finds its own files as the latest revision and
answers without writing again.

A saved revision is a draft: its namespace's writers read it, and no session is served
it.

The audit row records names, numbers and hashes (`save_audit_subject`): the audit log
outlives an erasure, so no file text and no note reach it.
"""

from __future__ import annotations

import functools
import json
from typing import TYPE_CHECKING, Any

from server.auth import machines
from server.auth.sharing import collection_kind
from server.core import leases
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models_skills import (
    SkillCurrent,
    SkillNote,
    SkillOperation,
    SkillSaveInput,
    SkillSaveOutput,
)
from server.identity.app.caller_home import is_memory_home
from server.identity.app.namespace_kinds import kind_map
from server.identity.app.skills import checked, loaded_frontmatter, notes
from server.identity.domain.skill_drafts import (
    NOTE_CHARS_MAX,
    SOURCE_CHARS_MAX,
    bound_refusal,
    by_skill,
    contributors,
)
from server.identity.domain.skill_format import SKILL_FILE, PackageReport, _utf8, label_fault
from server.identity.domain.skill_state import DRAFT, SAVE, SkillState, fold
from server.identity.store import skills as repo
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

# 128_skills.sql made the table: a build below it has no erasure step for a skill.
SKILLS_MIGRATION = 128  # tests/unit/test_skills_migration_constant.py ties it to the file

_LABEL_RULES = {
    "hidden_text": "holds a character that hides or reorders text",
    "secret": "reads as a credential or another secret",
}


def lease_name(org: str, namespace: str) -> str:
    """The claim every write of a namespace's skills holds."""
    return "skills:" + json.dumps([org, namespace])


def refuse_label(field: str, text: str, most: int) -> None:
    """A label is stored beside the files and shown to a reviewer, so it keeps a bound
    and the two content rules that refuse a file. The refusal names the field, never its
    value."""
    if len(text) > most:
        raise ValidationError(f"{field} is over {most} characters")
    if fault := label_fault(text):
        raise ValidationError(f"{field} {_LABEL_RULES[fault]}")


def _refuse_labels(input: SkillSaveInput) -> None:
    """The labels of a save: its note and its source."""
    source = input.source
    refuse_label("note", input.note, NOTE_CHARS_MAX)
    refuse_label("source.repo", source.repo, SOURCE_CHARS_MAX)
    refuse_label("source.path", source.path, SOURCE_CHARS_MAX)
    refuse_label("source.commit", source.commit, SOURCE_CHARS_MAX)


async def _refuse_namespace(org: str, namespace: str) -> None:
    """A skill lives in a memory namespace. A collection is known by its name; any
    other kind is read fail-closed, so a kind that cannot be read refuses the save."""
    if collection_kind(namespace):
        raise ValidationError("a collection holds no skill: save it to a memory namespace")
    kinds = await kind_map(org, fail_closed=True)
    if not is_memory_home(kinds, namespace):
        raise ValidationError(
            f"a namespace of kind {kinds[namespace]!r} holds no skill: save it to a memory "
            "namespace"
        )


def _row(
    input: SkillSaveInput,
    report: PackageReport,
    operations: list[SkillOperation],
    state: SkillState,
    author: dict[str, str],
    auth: AuthInfo | None,
) -> dict[str, Any]:
    """The `save` row: the next revision and `seq` of the name, the files, and who is
    behind them."""
    content = next(f.text for f in input.files if f.path == SKILL_FILE)
    frontmatter = loaded_frontmatter(content) or {}
    latest = state.revisions.get(state.latest_revision)
    source = input.source.model_dump()
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": report.name,
        "seq": state.next_seq,
        "act": SAVE,
        "revision": state.next_revision,
        "content_sha256": report.content_sha256,
        "description": report.description,
        # `disable-model-invocation` is the format's key for "a person asks for this one".
        "listed": 0 if frontmatter.get("disable-model-invocation") is True else 1,
        "content": content,
        "files": {f.path: f.text for f in input.files if f.path != SKILL_FILE},
        "op_names": [op.name for op in operations],
        "contributors": contributors(
            (auth.subject, auth.creator) if auth is not None else (),
            state,
            latest.row["contributors"] if latest is not None else (),
        ),
        "note": input.note,
        "origin": json.dumps({"source": source} if any(source.values()) else {}),
        **author,
        # A token bound to one end user is refused, so no skill is filed under a user.
        "user_id": "-",
        "build_commit": settings.build_commit,
        "at": naive_utc_now_seconds(),
    }


async def handle_skill_save(input: SkillSaveInput) -> SkillSaveOutput:
    # Lazy: server.auth.context pulls in authz, which imports the op modules, and the
    # knowledge write path imports its own plane.
    from server.auth.context import current_auth
    from server.knowledge.app.writes import authorship_of

    auth = current_auth()
    if auth is not None and auth.read_user_id:
        raise ValidationError(
            "a token bound to one end user saves no skill: a skill belongs to its namespace"
        )
    _refuse_labels(input)
    # `actor` from the token and the class from the op; the body may only downgrade it.
    author = authorship_of(agent="", session_id="", source_class=input.source_class)
    await _refuse_namespace(input.org, input.namespace)
    if not await machines.fleet_at(get_client(), SKILLS_MIGRATION):
        raise OverloadedError(
            "not every replica stores skills yet; retry once the rollout is done",
            retry_after_s=30,
        )
    report, operations = await checked(input.files, input.namespace)
    answer = functools.partial(
        SkillSaveOutput,
        namespace=input.namespace,
        name=report.name,
        content_sha256=report.content_sha256,
        findings=notes(report.findings),
        operations=operations,
    )
    if not report.ok:
        return answer(written=False, refusals=notes(report.refusals))
    # A save is two reads and one insert. The claim keeps the key until an insert the
    # server has not answered can no longer land, so the next writer never reads a state
    # that insert is about to change.
    async with leases.holding(
        lease_name(input.org, input.namespace), ttl_s=60, wait_s=5.0, settle_writes=True
    ) as held:
        if not held:
            raise OverloadedError("another skill of this namespace is being saved; retry shortly")
        with own_write_reads():
            held_rows = await repo.namespace_acts(input.org, [input.namespace])
            rows = await repo.skill_acts(input.org, input.namespace, report.name)
        state = fold(rows)
        latest = state.revisions.get(state.latest_revision)
        seen = functools.partial(
            answer,
            written=False,
            revision=state.latest_revision,
            revision_state=latest.state if latest is not None else "",
        )
        if latest is not None and latest.content_sha256 == report.content_sha256:
            return seen()
        if input.expected_revision != state.latest_revision:
            current = SkillCurrent(
                revision=state.latest_revision,
                content_sha256=latest.content_sha256 if latest is not None else "",
            )
            return seen(conflict=True, current=current)
        states = {name: fold(found) for (_, name), found in by_skill(held_rows).items()}
        refusal = bound_refusal(
            report.name,
            states,
            service_account=auth is not None and auth.is_service_account,
        )
        if refusal is not None:
            return seen(refusals=[SkillNote(code=refusal.code, message=refusal.message)])
        await repo.insert_rows([_row(input, report, operations, state, author, auth)])
    return answer(written=True, revision=state.next_revision, revision_state=DRAFT)


def save_audit_subject(input: SkillSaveInput, response: dict[str, Any]) -> dict[str, Any]:
    """What a save's audit row records, never a file's text or the note: the skill, the
    revision, the hash and size of the files sent, and whether the call stored them."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": str(response["name"]),
        "revision": int(response["revision"]),
        "content_sha256": str(response["content_sha256"]),
        "bytes": sum(len(_utf8(f.text)) for f in input.files),
        "file_count": len(input.files),
        "written": bool(response["written"]),
        "conflict": bool(response["conflict"]),
    }
