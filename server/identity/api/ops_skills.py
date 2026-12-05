"""The `skill` operations the registry serves; wire models are in models_skills.py."""

from __future__ import annotations

from server.identity.api.models_skills import SkillCheckInput, SkillCheckOutput
from server.identity.app.skills import handle_skill_check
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

OPERATIONS: list[Operation] = [skill_check]
