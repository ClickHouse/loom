"""Wire models of `deployment.status`: a platform admin's view of the deployment's shape,
stores, memory authority and moves (docs/operations/deployment-moves.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ShapeName = Literal["lite", "clickhouse", "clickhouse+postgres"]


class DeploymentStatusInput(BaseModel):
    """This deployment's shape, stores, memory authority and moves (platform admin)."""

    moves_limit: int = Field(
        default=20, ge=1, le=200, description="The latest moves listed, at most; 1 to 200."
    )


class DeploymentStore(BaseModel):
    kind: Literal["chdb", "clickhouse", "postgres"] = Field(
        description="chdb for Loom Lite's embedded engine."
    )
    address: str = Field(
        description="host:port/database with no user or password; Loom Lite's data "
        "directory; empty for a Postgres DSN that is not a URL."
    )
    version: str = Field(description="The server's version.")
    secure: bool = Field(
        description="Whether the connection requires TLS: for Postgres, a DSN whose sslmode "
        "is require, verify-ca or verify-full; false for chdb."
    )


class DeploymentMove(BaseModel):
    move_id: str = Field(description="The move's id; an absorb's starts with `absorb:`.")
    role: Literal["source", "target"] = Field(
        description="Whether these stores were the move's or the absorb's source or its target."
    )
    source: str = Field(description="The stores moved or absorbed from, with no password.")
    target: str = Field(description="The stores moved or absorbed into, with no password.")
    from_shape: ShapeName
    to_shape: ShapeName
    state: Literal["copying", "copied", "moved", "released"] = Field(
        description="copying: a run that has not completed (rerun it to resume); copied: the "
        "same for a move, and on an absorb's source, its absorbed orgs suspended while it "
        "serves the others; moved: done, and a source refuses to serve; released: a source "
        "let serve again."
    )
    started_at: datetime
    updated_at: datetime
    actor: str = Field(
        description="Who ran it: `process:cli:<user>` for the CLI, the platform admin's "
        "subject for an absorb asked for through `instance.absorb`."
    )


class DeploymentAbsorb(BaseModel):
    absorb_id: str = Field(
        description="The absorb's id, which `instance.absorb` `abandon` and `loom instance "
        "absorb --abandon` take."
    )
    deployment_id: str = Field(description="The id of the deployment it brings orgs from.")
    source: str = Field(
        description="That deployment's ClickHouse as a pass recorded it, with no password; "
        "empty before a pass got that far."
    )
    orgs: list[str] = Field(
        description="The orgs it claims here: no import, create, sign-up or other absorb "
        "takes their names until it lands or is abandoned."
    )


class DeploymentNextMove(BaseModel):
    to_shape: ShapeName
    what: str = Field(description="Where the move takes the deployment.")
    command: str = Field(
        description="The command, a dry run until --apply is added; run it with every "
        "process of the deployment stopped."
    )


class DeploymentBringIn(BaseModel):
    what: str = Field(description="What comes in, and what stays behind.")
    command: str = Field(
        description="The command, run here with this deployment's settings: a dry run until "
        "--apply is added."
    )


class DeploymentStatusOutput(BaseModel):
    shape: ShapeName = Field(
        description="lite (Loom Lite), clickhouse, or clickhouse+postgres (the Postgres "
        "memory authority beside ClickHouse)."
    )
    deployment_id: str = Field(
        description="The id the stores record at the first boot; empty until then."
    )
    authority: Literal["clickhouse", "postgres"] = Field(
        description="Where live memory is kept: the memory authority."
    )
    authority_epoch: int = Field(
        description="Raised by each switch and move of the authority; 0 before one is recorded."
    )
    clickhouse: DeploymentStore
    postgres: DeploymentStore | None = Field(description="Null without the Postgres authority.")
    version: str = Field(description="This server's release.")
    build_commit: str = Field(description="This server's build commit.")
    moves: list[DeploymentMove] = Field(
        description="The moves and absorbs these stores took part in, the latest first."
    )
    absorbs: list[DeploymentAbsorb] = Field(
        description="The absorbs of another deployment's orgs begun here that have not "
        "landed, each to finish with its last pass or to abandon."
    )
    next_moves: list[DeploymentNextMove] = Field(
        description="The moves open to this deployment: up the ladder or sideways, never down."
    )
    bring_in: list[DeploymentBringIn] = Field(
        description="The ways to bring another installation's orgs into this deployment."
    )
