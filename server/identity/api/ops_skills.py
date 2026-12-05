"""The `skill` operations the registry serves; wire models are in models_skills.py."""

from __future__ import annotations

from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillCheckOutput,
    SkillGetInput,
    SkillGetOutput,
    SkillListInput,
    SkillListOutput,
)
from server.identity.app.skills import handle_skill_check, handle_skill_get, handle_skill_list
from server.operations.base import Operation, Role

skill_check = Operation(
    name="skill.check",
    maturity="experimental",
    input_model=SkillCheckInput,
    output_model=SkillCheckOutput,
    handler=handle_skill_check,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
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
)

OPERATIONS: list[Operation] = [skill_check, skill_list, skill_get]
