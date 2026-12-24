"""`compliance.export`: the plan of one org's evidence pack for a window. The op answers the
plan; the stream route it names (POST /v1/compliance/pack) writes the zip.

Required role: ORG_ADMIN of the org, or platform admin for any org. Not on MCP.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, get_args

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from server.core.input_bounds import ClosedModel
from server.insights.domain.compliance import SCOPE, Section

PACK_PATH = "/v1/compliance/pack"


class ComplianceExportInput(BaseModel):
    """Plans one org's evidence pack and writes no file; POST /v1/compliance/pack streams it.

    The plan holds the window as covered, each file's size estimate, the role's fixed
    sentence and the body to post to the stream route. The pack holds what the caller's own
    reads return. Platform admin for any org, org admin for its own; not on MCP."""

    org: str = Field(..., min_length=1, max_length=128)
    since: AwareDatetime = Field(..., description="Window start, inclusive.")
    until: AwareDatetime = Field(..., description="Window end, exclusive; clamped to now.")
    sections: list[Section] = Field(
        default_factory=lambda: list(get_args(Section)),
        min_length=1,
        max_length=len(get_args(Section)),
        description="The sections to export; default every section.",
    )
    read_rows: bool = Field(
        False,
        description="Add the read-audit rows file (reads.jsonl) after the summary;"
        " default false: the summary only.",
    )

    @field_validator("sections")
    @classmethod
    def _once_each(cls, value: list[Section]) -> list[Section]:
        # The pack's file order is fixed whatever order the caller sent.
        return list(dict.fromkeys(value))


class CompliancePackBody(ComplianceExportInput, ClosedModel):
    """The body of POST /v1/compliance/pack: the fields of a plan's `stream.body`. The
    route is no op and answers no `ignored_args`, so it takes no unknown key."""


class SectionEstimate(BaseModel):
    # One of the pack's files: a section, or `reads` with read_rows.
    section: str
    # Its estimated size in bytes: the rows in scope times the section's bytes per row.
    bytes: int


class StreamPlan(BaseModel):
    # The route that streams the pack: /v1/compliance/pack.
    path: str = PACK_PATH
    # The body to POST to it: the op's fields the request sent, `until` clamped to the plan's.
    body: dict[str, Any]


class ComplianceExportOutput(BaseModel):
    org: str
    # The window as the pack covers it: since inclusive, until exclusive, clamped to now.
    since: datetime
    until: datetime
    # `org_admin` or `platform_admin`: the reads the pack holds are this role's.
    role: str
    scope: str = SCOPE
    # The role's fixed sentence of what its reads leave out, as the manifest states it.
    scope_statement: str
    # Each file of the pack in its order, with its estimated size.
    sections: list[SectionEstimate]
    estimated_bytes: int
    # compliance_export_max_bytes: the most one pack holds.
    max_bytes: int
    # The audit key active now; the manifest names the key that signs it.
    key_id: str
    stream: StreamPlan
